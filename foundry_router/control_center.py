"""Coordinator control center: observation history, alerts and operator actions.

What it stores and why (contract `foundry.cc.v1`, docs/CONTROL_CENTER.md):

  coordinator facts  task state, phase, attempt, active session, transitions,
                     pending approvals bound to a revision and artifact hashes
  Kilo facts         sessions (tree via parent ids), messages, parts (text,
                     published reasoning, tools), todo, workspace MCP and
                     capability snapshots, pending questions / permissions
  Foundry facts      read straight from Foundry's own tables at query time
                     (request_log, perf_samples, usage_events, media_jobs), so
                     a model call is never counted twice
  operator actions   typed, idempotent, actor-attributed, expiring; Foundry only
                     stores them. The coordinator process that owns the engine
                     claims them, re-validates and applies them, then reports
                     delivered / applied / rejected. Foundry never edits the
                     coordinator's state and never talks to Kilo.
  alerts             derived from observations and from the watchdog below,
                     deduplicated by a stable key, acknowledged separately from
                     the thing they point at (acknowledging answers nothing)

Every observation is redacted here (foundry_training.redact, plus every secret
Foundry knows) before it is stored, sent to a browser or searched; the bridge
redacts first as well. The browser authenticates with a short-lived HttpOnly
session made from an operator-scoped key, never the key itself.

The watchdog runs inside Foundry, separately from the coordinator: when a
coordinator or bridge stops heart-beating, the alert comes from here. A Foundry
that is down cannot alert about itself; the page shows "Foundry unreachable"
when its own stream fails.
"""

from __future__ import annotations

import contextlib
import contextvars
import copy
import functools
import hashlib
import hmac
import json
import logging
import math
import re
import secrets
import sqlite3
import threading
import time
import uuid
from typing import Any, Callable, Iterable, Optional

log = logging.getLogger(__name__)

CONTRACT = "foundry.cc.v1"

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS cc_sources (
      source_id TEXT PRIMARY KEY, kind TEXT, client_id TEXT, version TEXT, host TEXT,
      capabilities TEXT, detail TEXT, first_seen REAL, last_seen REAL, last_source_ts REAL,
      seq INTEGER)""",
    """CREATE TABLE IF NOT EXISTS cc_tasks (
      project_id TEXT, task_id TEXT, state TEXT, data TEXT, source_ts REAL, received_ts REAL,
      seq INTEGER, PRIMARY KEY (project_id, task_id))""",
    """CREATE TABLE IF NOT EXISTS cc_transitions (
      project_id TEXT, task_id TEXT, src_id INTEGER, ts REAL, from_state TEXT, to_state TEXT,
      actor TEXT, session_id TEXT, data TEXT, PRIMARY KEY (project_id, task_id, src_id))""",
    """CREATE TABLE IF NOT EXISTS cc_sessions (
      session_id TEXT PRIMARY KEY, project_id TEXT, task_id TEXT, run_id TEXT, role TEXT,
      phase TEXT, attempt INTEGER, parent_id TEXT, title TEXT, agent TEXT, model TEXT,
      provider TEXT, status TEXT, status_source TEXT, status_ts REAL, created_ts REAL,
      ended_ts REAL, outcome TEXT, last_activity_ts REAL, updated_ts REAL, data TEXT,
      seq INTEGER)""",
    "CREATE INDEX IF NOT EXISTS idx_cc_sessions_task ON cc_sessions(project_id, task_id)",
    # v0.181.127: the alert auto-clear reads every task's state on each watchdog round; from
    # the table that meant reading past every task's data (1.5 s with the lock held)
    "CREATE INDEX IF NOT EXISTS idx_cc_tasks_state ON cc_tasks(project_id, task_id, state)",
    "CREATE INDEX IF NOT EXISTS idx_cc_sessions_parent ON cc_sessions(parent_id)",
    """CREATE TABLE IF NOT EXISTS cc_messages (
      message_id TEXT PRIMARY KEY, session_id TEXT, project_id TEXT, role TEXT,
      created_ts REAL, completed_ts REAL, data TEXT, seq INTEGER)""",
    "CREATE INDEX IF NOT EXISTS idx_cc_messages_session ON cc_messages(session_id, created_ts)",
    """CREATE TABLE IF NOT EXISTS cc_parts (
      part_id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT, project_id TEXT, kind TEXT,
      ts REAL, text TEXT, data TEXT, seq INTEGER, received_ts REAL)""",
    "CREATE INDEX IF NOT EXISTS idx_cc_parts_session ON cc_parts(session_id, ts)",
    """CREATE TABLE IF NOT EXISTS cc_snapshots (
      id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, project_id TEXT, session_id TEXT,
      scope TEXT, hash TEXT, data TEXT, source_ts REAL, received_ts REAL, confirmed_ts REAL)""",
    "CREATE INDEX IF NOT EXISTS idx_cc_snap ON cc_snapshots(kind, project_id, session_id, id)",
    """CREATE TABLE IF NOT EXISTS cc_pending (
      request_id TEXT PRIMARY KEY, kind TEXT, project_id TEXT, task_id TEXT, session_id TEXT,
      status TEXT, data TEXT, created_ts REAL, resolved_ts REAL, seq INTEGER)""",
    """CREATE TABLE IF NOT EXISTS cc_feed (
      seq INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, kind TEXT, project_id TEXT,
      session_id TEXT, entity_id TEXT)""",
    """CREATE TABLE IF NOT EXISTS cc_alerts (
      alert_id TEXT PRIMARY KEY, dedupe_key TEXT UNIQUE, kind TEXT, severity TEXT,
      project_id TEXT, task_id TEXT, session_id TEXT, request_id TEXT, title TEXT,
      detail TEXT, status TEXT, created_ts REAL, updated_ts REAL, ack_by TEXT, ack_ts REAL,
      resolved_ts REAL, resolution TEXT, seq INTEGER)""",
    "CREATE INDEX IF NOT EXISTS idx_cc_alerts_status ON cc_alerts(status, updated_ts)",
    """CREATE TABLE IF NOT EXISTS cc_alert_log (
      id INTEGER PRIMARY KEY AUTOINCREMENT, alert_id TEXT, ts REAL, event TEXT, actor TEXT,
      detail TEXT)""",
    """CREATE TABLE IF NOT EXISTS cc_actions (
      action_id TEXT PRIMARY KEY, idem_key TEXT UNIQUE, actor TEXT, kind TEXT,
      project_id TEXT, task_id TEXT, run_id TEXT, session_id TEXT, request_id TEXT,
      payload TEXT, summary TEXT, expected TEXT, status TEXT, status_detail TEXT,
      created_ts REAL, expires_ts REAL, claimed_by TEXT, claimed_ts REAL, updated_ts REAL,
      result TEXT, seq INTEGER)""",
    "CREATE INDEX IF NOT EXISTS idx_cc_actions_status ON cc_actions(status, created_ts)",
    "CREATE INDEX IF NOT EXISTS idx_cc_actions_task ON cc_actions(project_id, task_id, kind, "
    "created_ts)",
    # one live action per pending request: two tabs can't both answer it
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_cc_actions_live_request ON cc_actions(request_id) "
    "WHERE request_id != '' AND status IN ('accepted','claimed','queued','delivered','applied')",
    """CREATE TABLE IF NOT EXISTS cc_action_log (
      id INTEGER PRIMARY KEY AUTOINCREMENT, action_id TEXT, ts REAL, status TEXT, actor TEXT,
      detail TEXT)""",
    """CREATE TABLE IF NOT EXISTS cc_op_sessions (
      token_hash TEXT PRIMARY KEY, actor TEXT, client_id TEXT, scopes TEXT, projects TEXT,
      csrf TEXT, created_ts REAL, expires_ts REAL, last_seen REAL)""",
    """CREATE TABLE IF NOT EXISTS cc_drafts (
      actor TEXT, target TEXT, text TEXT, updated_ts REAL, PRIMARY KEY (actor, target))""",
    "CREATE TABLE IF NOT EXISTS cc_settings (key TEXT PRIMARY KEY, value TEXT)",
    # proactive helper lanes (coordinator v0.118.0): units with their result
    # envelope, immutable artifact metadata (+ a small thumbnail when the bridge
    # sent one), and each project's lane kill-switch state
    """CREATE TABLE IF NOT EXISTS cc_lane_units (
      unit_id TEXT PRIMARY KEY, project_id TEXT, task_id TEXT, lane TEXT, status TEXT,
      session_id TEXT, parent_session TEXT, parent_unit TEXT, artifact_id TEXT, data TEXT,
      updated_ts REAL, received_ts REAL, seq INTEGER)""",
    "CREATE INDEX IF NOT EXISTS idx_cc_lane_task ON cc_lane_units(project_id, task_id)",
    """CREATE TABLE IF NOT EXISTS cc_artifacts (
      artifact_id TEXT PRIMARY KEY, project_id TEXT, task_id TEXT, rel_path TEXT, generation INTEGER,
      sha256 TEXT, status TEXT, data TEXT, thumb TEXT, mime TEXT, received_ts REAL, seq INTEGER)""",
    # build replay (coordinator v0.168.0, docs/plans/BLENDER_BUILD_REPLAY_PLAN.md R2): one
    # row per Blender run, the journal entry plus its small render thumbnails
    """CREATE TABLE IF NOT EXISTS cc_build_runs (
      run_id TEXT PRIMARY KEY, project_id TEXT, task_id TEXT, ts REAL, data TEXT, thumbs TEXT,
      received_ts REAL, seq INTEGER)""",
    "CREATE INDEX IF NOT EXISTS idx_cc_build_task ON cc_build_runs(project_id, task_id, ts)",
    """CREATE TABLE IF NOT EXISTS cc_lane_state (
      project_id TEXT PRIMARY KEY, paused INTEGER, data TEXT, received_ts REAL)""",
    # batch ids a source already delivered (v0.122): a retried batch the server
    # stored before the reply was lost is answered from here, not re-applied
    # project-wide pause status the coordinator reports (v0.123): heartbeat
    # `projects: {pid: status}` or a `project` observation; one row per project
    """CREATE TABLE IF NOT EXISTS cc_project_status (
      project_id TEXT PRIMARY KEY, data TEXT, source_id TEXT, source_ts REAL, received_ts REAL,
      seq INTEGER)""",
    """CREATE TABLE IF NOT EXISTS cc_batches (
      source_id TEXT, batch_id TEXT, boot_id TEXT, ts REAL, result TEXT,
      PRIMARY KEY (source_id, batch_id))""",
    # coordinator events the digest and the alert policy read (alerts.py):
    # self_heal, operator_notice, decision outcomes, prep queue results
    """CREATE TABLE IF NOT EXISTS cc_coord_events (
      event_id TEXT PRIMARY KEY, project_id TEXT, task_id TEXT, kind TEXT, ts REAL,
      detail TEXT, received_ts REAL)""",
    "CREATE INDEX IF NOT EXISTS idx_cc_coord_events_ts ON cc_coord_events(ts)",
]
# coordinator event kinds (or detail.alert_class values) that raise their own
# alert; the policy in alerts.py decides which of them are pushed
EVENT_ALERT_CLASSES = ("self_repair_exhausted", "prep_failed", "pause_forgotten", "watch")


def event_alert_class(kind: str, detail: dict) -> str:
    """The alert class a coordinator event asks for ('' = none, digest only).
    Read defensively: detail.alert_class / detail.alert name it, or the event
    kind is the class itself, or a self_heal event says the caps ran out."""
    d = detail if isinstance(detail, dict) else {}
    for k in ("alert_class", "alert"):
        v = d.get(k)
        if isinstance(v, str) and v in EVENT_ALERT_CLASSES:
            return v
    if kind in EVENT_ALERT_CLASSES:
        return kind
    if kind == "self_heal" and (d.get("exhausted") is True
                                or str(d.get("outcome") or "") == "exhausted"):
        return "self_repair_exhausted"
    return ""
LANE_STATUS_EDGE = {"pending": "queued", "deferred": "deferred", "running": "waiting",
                    "done": "completed", "delivered": "completed", "failed": "failed",
                    "timed_out": "failed", "cancelled": "stale", "skipped": "stale"}
MAX_THUMB_B64 = 600_000

# Backend collection / retention settings (operator-editable, authenticated).
# Display preferences live in the browser and never reach these.
DEFAULTS: dict[str, Any] = {
    "retention_days": 14,            # observations, parts, snapshots, feed
    "action_retention_days": 90,     # actions, alerts and their audit logs
    "collect_reasoning": True,       # store reasoning text Kilo publishes
    "collect_tool_output": True,     # store (redacted, capped) tool results
    "max_part_chars": 60000,         # per text / reasoning part
    "max_tool_chars": 20000,         # per tool input / output
    "coordinator_expiry_s": 120,     # watchdog: no coordinator heartbeat for this long
    "bridge_expiry_s": 90,           # watchdog: no bridge heartbeat for this long
    "action_ttl_s": 3600,            # an unclaimed action expires after this
    "max_instruction_chars": 20000,
    "rate_per_minute": 30,           # operator mutations per actor
    "session_hours": 12,             # operator browser session lifetime
    "min_refresh_s": 2,              # server-enforced floor for polling clients
    # alert auto-clear (watchdog sweep, autoclear_alerts): an alert whose
    # condition is gone resolves itself (stored, never deleted)
    "alert_autoclear": True,
    "alert_error_quiet_hours": 24,   # coordinator_error: no recurrence for this long
    "alert_info_hours": 24,          # completion / queue_exhausted records age out
}
SETTING_LIMITS = {
    "retention_days": (1, 365), "action_retention_days": (7, 3650),
    "max_part_chars": (2000, 200000), "max_tool_chars": (1000, 100000),
    "coordinator_expiry_s": (30, 3600), "bridge_expiry_s": (30, 3600),
    "action_ttl_s": (60, 86400), "max_instruction_chars": (1000, 100000),
    "rate_per_minute": (1, 600), "session_hours": (1, 168), "min_refresh_s": (1, 60),
    "alert_error_quiet_hours": (1, 720), "alert_info_hours": (1, 720),
}

ACTION_KINDS = ("answer_question", "reply_permission", "approve_review", "reject_review",
                "pause", "resume", "cancel", "unblock", "instruction", "withdraw_instruction",
                "lanes", "decision_answer", "project_pause", "project_resume",
                "lead_case_pause", "lead_case_takeover", "lead_case_instruct", "lead_case_resume",
                "assistant_plan", "assistant_run", "client_restart", "client_reload_kilo_config",
                "tracks_analyze", "tracks_propose", "track_start", "track_stop", "track_merge",
                "track_status", "set_max_agents", "track_bring_home", "track_set_slot",
                "client_service_enable",
                "memory_add", "memory_edit", "playbook_add", "playbook_edit",
                "queue_approve", "queue_reorder", "queue_deps", "queue_requeue",
                "prep_add", "prep_remove", "prep_reorder", "prep_run_now",
                "build_rerun",
                "order_add", "order_cancel", "extend_time",
                "studio_edits_answer", "kit_status", "kit_upgrade", "replay", "grade_work",
                "example_hide", "memory_check", "fixed_tasks")
# v0.181.368: what a caller who is not an admin may send for their own project: {kind: fields},
# None = every field the kind has. Being the project's owner says which project, not what an
# action may hold: what runs a command, reads a path of the coordinator's machine, or changes
# what every project there shares (D17: the settings only an admin changes) stays with admins.
# A kind that is not here is refused, so a new one starts closed (tests/test_user_actions_v368.py).
USER_ACTIONS: dict = {
    **{k: None for k in (
        "answer_question", "reply_permission", "approve_review", "reject_review", "pause",
        "resume", "cancel", "unblock", "instruction", "withdraw_instruction", "lanes",
        "decision_answer", "project_pause", "project_resume", "lead_case_pause",
        "lead_case_takeover", "lead_case_instruct", "lead_case_resume", "assistant_plan",
        "assistant_run", "tracks_analyze", "tracks_propose", "track_start", "track_stop",
        "track_merge", "track_status", "track_bring_home", "track_set_slot", "memory_add",
        "memory_edit", "queue_approve", "queue_reorder", "queue_deps", "queue_requeue",
        "prep_remove", "prep_reorder", "prep_run_now", "build_rerun", "order_cancel",
        "extend_time", "studio_edits_answer", "kit_status", "kit_upgrade")},
    "prep_add": frozenset(("kind", "message", "body", "source", "patch_text", "after_task",
                           "after_state", "after_actions", "hold_tasks", "hold_minutes",
                           "paths", "position")),
    "order_add": frozenset(("kind", "minutes", "reset", "task", "note", "gap_minutes",
                            "per_day")),
}
ADMIN_ACTIONS = ("client_restart", "client_reload_kilo_config", "client_service_enable",
                 "playbook_add", "playbook_edit", "set_max_agents", "replay", "grade_work",
                 "example_hide", "memory_check", "fixed_tasks")
USER_PREP_KINDS = ("patch", "branch")
USER_AFTER_ACTIONS = ("kilo_config_apply",)
USER_AFTER_PREFIX = ("resume:", "release_hold:")
USER_ORDER_KINDS = ("keep_going", "pause_all")


KEY_REUSED = ("an earlier action was already stored under this key, so this one was NOT stored; "
              "look at that one, then send this again")


def _request_hash(body: dict) -> str:
    """What was asked, without what may change when the same request is sent again: the key and
    the state the page saw."""
    b = {k: v for k, v in body.items() if k not in ("idempotency_key", "expected", "chat")}
    return hashlib.sha256(json.dumps(b, sort_keys=True, default=str).encode()).hexdigest()[:32]


def is_limited(role: str, projects, scopes) -> bool:
    """Whether a caller gets USER_ACTIONS only: a user who is not an admin, or an operator key
    that is limited to projects. Foundry's own callers pass scopes None."""
    return role == "user" or (bool(projects) and scopes is not None and
                              "admin" not in (scopes or []))


def user_action_problem(kind: str, payload: dict) -> str:
    """Why a limited caller may not send this (validated) payload; "" when they may."""
    if kind not in USER_ACTIONS:
        return f"{kind} is for admins"
    fields = USER_ACTIONS[kind]
    extra = sorted(set(payload) - fields) if fields is not None else []
    if extra:
        return f"{', '.join(extra)}: for admins"
    if kind == "prep_add":
        if payload.get("kind") not in USER_PREP_KINDS:
            return "a script entry runs a command on the coordinator's machine: for admins"
        if payload["kind"] == "patch" and payload.get("source"):
            return ("a patch file path is read on the coordinator's machine: for admins; paste "
                    "the patch instead")
        bad = [a for a in payload.get("after_actions") or []
               if a not in USER_AFTER_ACTIONS and not a.startswith(USER_AFTER_PREFIX)]
        if bad:
            return f"the after-action {bad[0].partition(':')[0]!r} is for admins"
    if kind == "order_add" and payload.get("kind") not in USER_ORDER_KINDS:
        return f"the standing order {payload.get('kind')!r} is for admins"
    return ""


# Standing orders (foundry_coordinator/orders.py; payloads in its control.py
# ORDER_KINDS) and the owner's own grant of minutes to one sprint: project-scoped,
# operator sessions, handed only to a coordinator that declares the `orders` feature.
# The orders and the watch log's last lines arrive as the heartbeat's `orders` and
# `watch_log` blocks (orders_view); the Automation page's Orders tab reads them.
ORDER_ACTIONS = ("order_add", "order_cancel", "extend_time")
# v0.181.327 (plan 11 R2, D25): the owner's answer on Studio hand edits the push left alone
EDITS_ACTIONS = ("studio_edits_answer",)
EDITS_CHOICES = ("accept", "merge", "discard")
EDITS_FEATURE = "studio_edits"
# v0.181.342 (gap audit item 32, plan 7.2): the New game page's Kit card: `kit status` and
# `kit upgrade` on a game's checkout (the upgrade's branch is queued as a Repo change);
# project-scoped operator actions, the owner's or an admin's, for a coordinator with `kit`
KIT_ACTIONS = ("kit_status", "kit_upgrade")
KIT_FEATURE = "kit"
# v0.181.374: the Quality tab's replay set (foundry_coordinator/replayset.py): replay {op}. An
# admin's: it may ask any persona, many times
REPLAY_ACTIONS = ("replay",)
REPLAY_FEATURE = "replay_set"
REPLAY_OPS = ("collect", "start", "stop", "case", "label")
# v0.181.434: the same tab's fixed test tasks (foundry_coordinator/fixed_tasks.py): fixed_tasks {op}. An
# admin's, and only admins see them: the block is in no list of what a user's page gets
FIXED_ACTIONS = ("fixed_tasks",)
FIXED_FEATURE = "fixed_tasks"
FIXED_OPS = ("collect", "start", "pause", "go_on", "stop", "task")
# v0.181.421: what became of each session of the finished sprints (foundry_coordinator/
# session_grades.py): grade_work {op}, the Training page's button. An admin's: it changes what the
# exports and the past work may use
GRADE_ACTIONS = ("grade_work",)
GRADE_FEATURE = "grade_work"
GRADE_OPS = ("count", "write", "stop")
# v0.181.422: worked examples from finished sprints (foundry_coordinator/work_cards.py):
# example_hide {card, hidden}: that sprint is never shown to a session again, or may be. An
# admin's: it changes the prompts of every later sprint of the project
EXAMPLE_ACTIONS = ("example_hide",)
EXAMPLE_FEATURE = "work_examples"
# v0.181.428: memory_check {}: the coordinator lists double notes and notes about files that are
# gone (foundry_coordinator/memory/care.py); the list comes with the memory snapshot
CARE_ACTIONS = ("memory_check",)
PREP_LIMITED_FEATURE = "prep_limited"
ORDER_KINDS = ("keep_going", "pause_all", "claude_agents")
ORDER_ID_RE = re.compile(r"^so-[0-9a-f]{10}$")
ORDER_RESET_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,39}$")
MAX_ORDER_MINUTES = 14 * 24 * 60
# Repo changes (self-driving part 3, 2026-10-28): project-scoped edits of the
# coordinator's prep queue (foundry_coordinator/prep_queue.py; payloads in its
# control.py PREP_KINDS), handed only to a coordinator that declares the
# `prep_queue` feature. The queue arrives as the heartbeat's `prep_queue` block
# (prep_view); the Automation page's Repo changes tab reads and edits it through
# /admin/api/automation/prep (automation_api.py).
PREP_ACTIONS = ("prep_add", "prep_remove", "prep_reorder", "prep_run_now")
PREP_KINDS_OF_ENTRY = ("patch", "branch", "script")
PREP_ID_RE = re.compile(r"^pq-[0-9a-f]{10}$")
MAX_PREP_TEXT = 8000
MAX_PREP_PATCH = 2_000_000
# Team Lead tracks (2026-10-22): project-scoped, operator sessions, claimed by a
# coordinator that declares the `tracks` feature (foundry_coordinator/control.py
# TRACK_KINDS has the payloads). The coordinator's heartbeat carries `tracks`
# {project: status} for the Automation page's Tracks tab (tracks_view).
TRACK_ACTIONS = ("tracks_analyze", "tracks_propose", "track_start", "track_stop", "track_merge",
                 "track_status", "set_max_agents", "track_bring_home", "track_set_slot")
# Distributed Foundry (lanes on slots), the Tracks tab's buttons:
#   track_bring_home {name, force_local?: bool}  a lane on a slot becomes a local track
#                    (force_local = go on here from the last commit fetched; the slot is away)
#   track_set_slot   {name, slot}   move a track to another Studio slot ("" / "none" unbinds)
#   track_start      also takes `slot` (one track) or `slots` {track: slot} (a proposal)
# handed only to a coordinator that declares `track_lanes` (an older one would refuse them)
TRACK_LANE_ACTIONS = ("track_bring_home", "track_set_slot")
TRACK_LANES_FEATURE = "track_lanes"
# The router's slot pool (Roblox game factory plan 8.2, phase 2.1; slot_pool.py): Access →
# Machines → Assign to sends slot_release {slot, to} to the project that has the slot, and once
# the slot is moved, slot_assigned {slot, from} to the project that got it. Only the slot pool
# queues them (never the public action API), handed only to a coordinator that declares the
# `slot_pool` feature.
# v0.181.371: slot_ask {slot: {...}} asks another project's coordinator whether the slot's host
# shows it in use (Force move), handed only to one that declares `slot_ask`
SLOT_POOL_ACTIONS = ("slot_release", "slot_assigned", "slot_ask")
# v0.181.434: orders of a plan agreed in the operator chat (talk_tools.py). Not in ACTION_KINDS: no
# route and no key can file one, only talk_action below, which the chat's card calls. Each is for the
# one source, with the one key, that the plan was checked on.
TALK_CLIENT_ACTIONS = ("talk_project_check", "talk_project_make")
TALK_SPRINT_ACTIONS = ("talk_sprint_check", "talk_sprint_add")
TALK_ACTIONS = TALK_CLIENT_ACTIONS + TALK_SPRINT_ACTIONS
TALK_TTL_S = 600
SLOT_ASK_FEATURE = "slot_ask"
SLOT_POOL_FEATURE = "slot_pool"
TRACK_SLOT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,39}$")
TRACK_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,39}$")
TRACK_PLAN_RE = re.compile(r"^trp-[0-9a-f]{12}$")
MAX_TRACK_SPRINTS = 20
MAX_AGENTS_LIMIT = 16
# project memory (Team Lead piece 4, 2026-10-22): the chat / Memory tab append to or
# edit one docs/memory file; the coordinator validates, commits and re-indexes.
# Payload {"file", "heading", "text", "task_id"?}; project-scoped, operator sessions
# only, handed only to a coordinator that declares the `project_memory` feature.
MEMORY_ACTIONS = ("memory_add", "memory_edit")
# Queue API (2026-10-23, review A2): edits of the coordinator's approved queue.
# Task-scoped, operator sessions, handed only to a coordinator that declares the
# `queue` feature; the coordinator re-checks everything (state, deps, cycles)
# and applies through its own engine methods — order is priority, no dispatch
# change. Payloads (foundry_coordinator/control.py QUEUE_KINDS):
#   queue_approve {deps?: [task ids], note?: str, track?: str}  may name a task
#                 the bridge hasn't reported yet (a planned sprint), so it skips
#                 the cc_tasks-row requirement and the stale-state check
#   queue_reorder {position: int >= 1} + expected {task_state}
#   queue_deps    {deps: [task ids]}   + expected {task_state} (QUEUED only)
#   queue_requeue {reason: str}        + expected {task_state} (CANCELLED only:
#                 COMPLETE stays closed, passed work is never rerun)
QUEUE_ACTIONS = ("queue_approve", "queue_reorder", "queue_deps", "queue_requeue")
MAX_QUEUE_DEPS = 20
MAX_QUEUE_NOTE = 500
MEMORY_FILE = re.compile(r"^(?:(?i:decisions|conventions|assets|known_issues)\.md|"
                         r"(?:tracks|sprints)/[A-Za-z0-9][A-Za-z0-9._-]{0,59}(?:\.md)?)$")
MAX_MEMORY_TEXT = 4000
MAX_MEMORY_HEADING = 120
# cross-project playbook (A1, 2026-10-23): same flow as MEMORY_ACTIONS against
# the coordinator's playbook repo; the project id routes the action, the edit is
# cross-project. Its snapshot arrives as a `memory` observation under the
# reserved project id PLAYBOOK_PROJECT with scope "playbook".
PLAYBOOK_ACTIONS = ("playbook_add", "playbook_edit")
PLAYBOOK_PROJECT = "@playbook"
PLAYBOOK_FILE = re.compile(r"^(?:templates|howto|fixes|scripts|formats)/"
                           r"[A-Za-z0-9][A-Za-z0-9._-]{0,59}(?:\.md)?$")
# Foundry Client stack actions (W3, 2026-10-22): claimed by the workstation
# client that heart-beats with source kind `client` (foundry_client/relay.py),
# never by the coordinator. Payloads:
#   client_restart            {"component": kilo|coordinator|rojo|supervisor, "force": bool}
#   client_reload_kilo_config {}   (Kilo re-reads kilo.jsonc; a safe restart when it can't)
#   client_service_enable     {"component": rojo|blender|acestep-music|stable-audio|kokoro-tts|
#                              chatterbox-tts, "enabled": bool}   (Team Lead 5: switch a
#                              service component on or off in the client's settings)
# Workstation-scoped, so project_id is "" and only an operator session that is
# not restricted to projects may create one; one live action per component.
CLIENT_ACTIONS = ("client_restart", "client_reload_kilo_config", "client_service_enable")
SERVICE_COMPONENTS = ("blender", "acestep-music", "stable-audio", "kokoro-tts", "chatterbox-tts")
CLIENT_TOGGLE = ("rojo",) + SERVICE_COMPONENTS
CLIENT_COMPONENTS = ("kilo", "opencode", "coordinator", "rojo", "supervisor") + SERVICE_COMPONENTS
CLIENT_FEATURE = "stack_control"
SOURCE_KINDS = ("bridge", "coordinator", "client")
# launch assistant (2026-10-21): a plain-language request becomes a checked plan
# (assistant_plan {text}); the operator confirms and the coordinator runs the
# picked steps (assistant_run {plan_id, steps}). Operator sessions only.
ASSISTANT_ACTIONS = ("assistant_plan", "assistant_run")
MAX_ASSISTANT_TEXT = 2000
# lead recovery case controls (v0.123): an operator pauses, takes over or adds an
# instruction to the task's current recovery case (the bridge's `lead` field).
# Payload {"case_id": str, "note": str (<= 2000; required for lead_case_instruct)};
# expected {"case_id", "case_state"}. Operator sessions only; only handed to a
# source that declares the `lead_manager` feature.
LEAD_ACTIONS = ("lead_case_pause", "lead_case_takeover", "lead_case_instruct", "lead_case_resume")
MAX_LEAD_NOTE = 2000
LEAD_STATES = ("DIAGNOSING", "REPAIRING", "UPGRADING", "RESUMING", "NEEDS_VICTOR", "DEFERRED",
               "RESOLVED", "CANCELLED")
LEAD_TERMINAL = ("RESOLVED", "CANCELLED")
# `project_pause` / `project_resume` (v0.123): an operator stops a whole
# project for an upgrade and starts it again. Project-scoped: task_id may be
# empty and there is no task-state stale check. Payloads:
#   project_pause  {"mode": "safe" | "now", "note": str (required, <= 500),
#                   "resume_after_upgrade": true (optional, only sent when true:
#                   the coordinator resumes the project by itself when it next
#                   starts on a different build than the one that paused)}
#   project_resume {"note": str (optional, <= 500)}
# "safe" = finish the current step, start nothing new; "now" = abort running
# sessions and helpers (state kept). Only handed to a source that declares the
# `project_pause` feature. The coordinator reports the result as the project
# status below (PROJECT_STATUS_FIELDS).
PROJECT_ACTIONS = ("project_pause", "project_resume")
PAUSE_MODES = ("safe", "now")
MAX_PAUSE_NOTE = 500
# the per-project status a coordinator reports, under heartbeat `projects`
# ({pid: status}) or as a `project` observation (project_id + these fields, at
# top level or under `status`)
PROJECT_STATUS_FIELDS = ("paused", "mode", "note", "actor", "since", "busy_sessions",
                         "running_helpers", "running_reviews", "safe_to_upgrade",
                         "resume_after_upgrade", "paused_version", "upgrade_resume")
# `decision_answer` (v0.122): an operator's answer to an open coordinator
# decision (obligations.decisions). Delivered through the existing claim route;
# the coordinator's control channel applies it with Obligations.answer(). Payload:
#   {"decision_id": str, "decision_kind": str, "answer": str (<= max_instruction_chars),
#    "option": str ("" = free-text answer only), "note": str (<= 2000),
#    "authority": "operator", "actor": <the signed-in operator, from the session>,
#    "question_hash": hash of the question the operator saw, "revision": str}
# expected: {"decision_id", "decision_status": "open", "question_hash"}. The
# authority is always "operator" (a request claiming any other authority is
# refused); a delegated policy or a model never answers through this route.
DECISION_AUTHORITY = "operator"
# version-compatibility gate on heartbeats (ok | warn | refuse)
SUPPORTED_CONTRACTS = (CONTRACT,)
MIN_SOURCE_VERSION = "0.121.0"
# the coordinator version a source declares (`coordinator_version`) is what the
# gate compares; foundry_router's own version says nothing about the engine
MIN_COORDINATOR_VERSION = "0.121.0"
COORDINATOR_MAJOR = 0
# action kinds a source must declare in its features/capabilities to be handed them
FEATURE_GATED_ACTIONS = {"decision_answer": "decision_answer", "project_pause": "project_pause",
                         "project_resume": "project_pause",
                         **{k: "lead_manager" for k in LEAD_ACTIONS},
                         **{k: "tracks" for k in TRACK_ACTIONS},
                         **{k: TRACK_LANES_FEATURE for k in TRACK_LANE_ACTIONS},
                         **{k: "project_memory" for k in MEMORY_ACTIONS},
                         **{k: "playbook" for k in PLAYBOOK_ACTIONS},
                         **{k: "queue" for k in QUEUE_ACTIONS},
                         **{k: "prep_queue" for k in PREP_ACTIONS},
                         **{k: "orders" for k in ORDER_ACTIONS},
                         **{k: SLOT_POOL_FEATURE for k in SLOT_POOL_ACTIONS},
                         "slot_ask": SLOT_ASK_FEATURE,
                         "owner_act": "owner_acts",
                         **{k: EDITS_FEATURE for k in EDITS_ACTIONS},
                         **{k: KIT_FEATURE for k in KIT_ACTIONS},
                         **{k: REPLAY_FEATURE for k in REPLAY_ACTIONS},
                         **{k: FIXED_FEATURE for k in FIXED_ACTIONS},
                         **{k: GRADE_FEATURE for k in GRADE_ACTIONS},
                         **{k: EXAMPLE_FEATURE for k in EXAMPLE_ACTIONS},
                         **{k: k for k in CARE_ACTIONS},
                         # build replay R4: re-run a journal entry on a slot
                         "build_rerun": "build_rerun"}
# observation types that only make sense inside a project: an empty project_id
# would bypass the per-key project allowlist, so they are refused
PROJECT_SCOPED_TYPES = ("task", "lane_unit", "artifact", "mcp", "config", "capabilities", "todo",
                        "lane_state", "transition", "pending", "project", "project_pause", "memory",
                        "build_run")
BATCH_MEMORY = 200                                # batch ids kept per source
# readiness classes that are not a product defect (the AU adapter's: scope,
# tooling, environment, runtime_sync, capability, credentials, model, tests,
# ownership, deps; "tools" kept for older adapters)
ENV_BLOCKER_CLASSES = ("environment", "runtime_sync", "ownership", "tools", "tooling",
                       "capability", "scope", "credentials", "model", "tests", "deps")
# an alert key that starts with ?1 (LIKE would read the "_" in an id as any character)
_KEY_STARTS = "substr(dedupe_key, 1, length(?1)) = ?1"
LIVE_ACTION = ("accepted", "claimed", "queued", "delivered")
FINAL_ACTION = ("applied", "rejected", "failed", "expired", "cancelled")
ACTION_STATUSES = LIVE_ACTION + FINAL_ACTION
PART_KINDS = ("text", "reasoning", "tool", "step-start", "step-finish", "file", "patch",
              "retry", "compaction", "agent", "subtask", "snapshot", "error", "unknown")
SEVERITIES = ("info", "warning", "high", "critical")
# an acknowledged alert that clears and comes back within this window reopens
# still acknowledged instead of alerting again (flapping sources)
REOPEN_QUIET_SECONDS = 6 * 3600
OPEN_ALERT = ("new", "acknowledged")
# info records: they say something happened, nothing waits on the operator
INFO_RECORD_KINDS = ("completion", "queue_exhausted")
# raised again on every observation while true: once resolved (acknowledged or
# aged out) the same key stays resolved instead of ringing again
STICKY_RESOLVED_KINDS = ("queue_exhausted",)
PERMISSION_REPLIES = ("once", "reject")       # "always" creates a persistent rule: not offered
# v0.181.297: tables whose rows are training material (harness transcripts, the
# coordinator's history, decisions and their outcomes). Retention removes a row of
# these only after its copy is verified on the training archive (training_vault.py).
# Not here: operator sessions (auth), drafts, and the snapshots (latest state only).
ARCHIVED_TABLES = frozenset({
    "cc_parts", "cc_messages", "cc_sessions", "cc_feed", "cc_pending", "cc_transitions",
    "cc_alerts", "cc_alert_log", "cc_actions", "cc_action_log", "cc_lane_units",
    "cc_artifacts", "cc_build_runs", "cc_batches", "cc_coord_events"})


class _Dup(Exception):
    """Leaves a transaction early: the live duplicate is returned after it."""


def key_fp(token: str, key_ref: str) -> str:
    """v0.181.319: the fingerprint of the key a control-center session signed in with, keyed
    by the session's own token (the stored value alone tells nothing about the key)."""
    return hmac.new((token or "").encode(), str(key_ref or "").encode(),
                    hashlib.sha256).hexdigest()[:24]


# alerts with the owner's own words or the names of other projects: not for a sign-in or key that
# is limited to projects
OWNER_ALERTS = ("goal", "key_projects")


class ControlError(ValueError):
    def __init__(self, message: str, code: str = "invalid", status: int = 400, **extra):
        super().__init__(message)
        self.code, self.status, self.extra = code, status, extra


def _j(v) -> str:
    return json.dumps(v, default=str, sort_keys=True)


def _uj(v, default=None):
    if v in (None, ""):
        return default
    try:
        return json.loads(v)
    except (TypeError, ValueError):
        return default


# v0.181.430: the center that stores something now. While not every secret is known to it, a long
# text is cut so that no half of one stays: it would not be found any more when all are known
_center: contextvars.ContextVar = contextvars.ContextVar("foundry_center", default=None)


def _storing(fn):
    """A method of the center that stores what was sent to it."""
    @functools.wraps(fn)
    def run(self, *args, **kw):
        t = _center.set(self)
        try:
            return fn(self, *args, **kw)
        finally:
            _center.reset(t)
    return run


def _cut(s: str, n: int) -> str:
    c = _center.get()
    if len(s) <= n or c is None or not getattr(c._secrets[1], "missing", ""):
        return s[:n]
    from foundry_training.redact import cut
    if n >= 200:
        return cut(s, n)
    # a name or an id: of one that is too long and has no end of a word, the same sign every time
    return cut(s, n).rstrip() or ("…" + hashlib.sha256(s.encode("utf-8", "replace")).hexdigest()[:40])[:n]


def _s(v, n: int = 160) -> str:
    return _cut(str(v if v is not None else ""), n)


def _f(v) -> Optional[float]:
    try:
        x = float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None
    # v0.181.329: never NaN or infinity (a reported value; JSON cannot carry them)
    return x if x is None or math.isfinite(x) else None


def _whole(v, cap: int = 10 ** 6) -> int:
    """A reported count: a whole number 0..cap, else 0 (never NaN or infinity)."""
    f = _f(v)
    return int(f) if f is not None and 0 <= f <= cap else 0


def _past_retention(st: dict, now: float, ts: Optional[float]) -> bool:
    """A row whose own time is already older than retention_days (v0.181.282).

    The coordinator re-sends its history when it reconnects: on 2026-12-04 parts from
    2026-10-18 came in again, and since an upsert refreshes received_ts, which the
    prune went by, they would have stayed another two weeks after every re-send. The
    prune goes by the row's own time too, and a re-sent coordinator event this old is
    not stored or alerted on (once pruned it would count as new). A row with no time of
    its own is kept."""
    if not ts or ts <= 0:
        return False
    try:
        days = float(st.get("retention_days") or 0)
    except (TypeError, ValueError):
        return False
    return days > 0 and ts < now - days * 86400


def _hash(v) -> str:
    return hashlib.sha256(_j(v).encode()).hexdigest()[:24]


def _cap(text, n: int) -> tuple[str, bool]:
    s = "" if text is None else str(text)
    return (s, False) if len(s) <= n else (_cut(s, n), True)


def _semver(v) -> Optional[tuple]:
    import re
    m = re.match(r"^\s*v?(\d+)\.(\d+)(?:\.(\d+))?", str(v or ""))
    return tuple(int(x or 0) for x in m.groups()) if m else None


def _server_version() -> str:
    try:
        from foundry_router import __version__
        return __version__
    except Exception:                                            # noqa: BLE001
        return ""


def source_features(payload: dict) -> Optional[list]:
    """The features a heartbeat declares, under either name: `features` or
    `capabilities` (top level or in `source`; a list, or a dict of flags), plus
    `source.capabilities.actions`. None when the source declares none at all
    (a legacy source)."""
    src = payload.get("source") or {}
    found, any_field = set(), False
    for v in (payload.get("features"), payload.get("capabilities"), src.get("features")):
        if isinstance(v, (list, tuple)):
            any_field = True
            found |= {str(x) for x in v if isinstance(x, (str, int))}
        elif isinstance(v, dict):
            any_field = True
            found |= {str(k) for k, x in v.items() if x}
    caps = src.get("capabilities")
    if isinstance(caps, dict) and isinstance(caps.get("actions"), list):
        any_field = True
        found |= {str(x) for x in caps["actions"]}
    return sorted(found) if any_field else None


def _count(v) -> int:
    try:
        return max(0, int(v or 0))
    except (TypeError, ValueError):
        return 0


def project_status(raw) -> Optional[dict]:
    """One reported project status, normalized (None: not a status object).
    Unknown keys are dropped; counts are non-negative ints; `safe_to_upgrade`
    is only true when the coordinator says so."""
    if not isinstance(raw, dict):
        return None
    if isinstance(raw.get("status"), dict):
        raw = {**raw, **raw["status"]}
    if not any(k in raw for k in PROJECT_STATUS_FIELDS):
        return None
    mode = _s(raw.get("mode"), 10)
    return {"paused": bool(raw.get("paused")),
            "mode": mode if mode in PAUSE_MODES else "",
            "note": _s(raw.get("note"), MAX_PAUSE_NOTE),
            "actor": _s(raw.get("actor"), 120),
            "since": _f(raw.get("since")),
            "busy_sessions": _count(raw.get("busy_sessions")),
            "running_helpers": _count(raw.get("running_helpers")),
            "running_reviews": _count(raw.get("running_reviews")),
            "safe_to_upgrade": raw.get("safe_to_upgrade") is True,
            "resume_after_upgrade": raw.get("resume_after_upgrade") is True,
            "paused_version": _s(raw.get("paused_version"), 40),
            "upgrade_resume": _upgrade_resume(raw.get("upgrade_resume"))}


def _upgrade_resume(raw) -> Optional[dict]:
    """The coordinator's last automatic resume after an upgrade, bounded."""
    if not isinstance(raw, dict):
        return None
    lst = lambda v, n, m: [_s(x, m) for x in (v if isinstance(v, list) else [])[:n]]  # noqa: E731
    return {"ts": _f(raw.get("ts")), "actor": _s(raw.get("actor"), 200),
            "authorized_by": _s(raw.get("authorized_by"), 120),
            "from_version": _s(raw.get("from_version"), 40),
            "to_version": _s(raw.get("to_version"), 40),
            "from_fingerprint": _s(raw.get("from_fingerprint"), 40),
            "to_fingerprint": _s(raw.get("to_fingerprint"), 40),
            "resumed": lst(raw.get("resumed"), 20, 200),
            "left_paused": lst(raw.get("left_paused"), 20, 120),
            "failed": lst(raw.get("failed"), 10, 300)}


def compat_state(payload: dict, server_version: str = "") -> tuple[str, str]:
    """ok | warn | refuse for one heartbeat. The contract is the hard gate. A
    source that declares a contract is gated on its declared
    `coordinator_version` (a different major, or one below
    MIN_COORDINATOR_VERSION, is refused). A legacy source (no contract or no
    coordinator_version) is compared on its own version and only ever warned."""
    src = payload.get("source") or {}
    contract = payload.get("contract") or src.get("contract")
    if contract and contract not in SUPPORTED_CONTRACTS:
        return "refuse", (f"contract {contract!r} is not supported (server speaks "
                          f"{', '.join(SUPPORTED_CONTRACTS)})")
    if src.get("kind") == "client":
        # a Foundry Client carries no coordinator version: gated on the contract
        # (above) and on declaring stack_control, which stack actions need
        if CLIENT_FEATURE not in (source_features(payload) or []):
            return "warn", f"the client does not declare the {CLIENT_FEATURE} feature"
        return ("ok", "") if contract else ("warn", "the client did not declare a contract")
    cv_raw = payload.get("coordinator_version") or src.get("coordinator_version")
    cv = _semver(cv_raw)
    if contract and cv_raw and not cv:
        return "refuse", f"coordinator version {str(cv_raw)[:40]!r} is not a version"
    if contract and cv:
        if cv[0] != COORDINATOR_MAJOR:
            return "refuse", (f"coordinator version {cv_raw} has major {cv[0]}; this server "
                              f"speaks coordinator {COORDINATOR_MAJOR}.x")
        if cv < _semver(MIN_COORDINATOR_VERSION):
            return "refuse", (f"coordinator version {cv_raw} is below "
                              f"{MIN_COORDINATOR_VERSION}")
        feats = source_features(payload)
        if src.get("kind") == "coordinator" and "decision_answer" not in (feats or []):
            return "warn", ("the coordinator does not declare the decision_answer feature: "
                            "decision answers are withheld from it")
        return "ok", ""
    ver = _semver(src.get("version"))
    srv = _semver(server_version)
    if ver and ver < _semver(MIN_SOURCE_VERSION):
        return "warn", f"source version {src.get('version')} is below {MIN_SOURCE_VERSION}"
    if ver and srv and ver[:2] != srv[:2]:
        return "warn", f"source version {src.get('version')} differs from server {server_version}"
    if not contract:
        return "warn", "the source did not declare a contract (pre-0.122 heartbeat)"
    return "ok", ""


# helpers.PHASES / REASON_CODES vocabulary (foundry_coordinator.helpers); the
# server keeps its own copy so it never imports the coordinator.
# "execution_timeout" is accepted as a legacy spelling of "timeout".
_TIMEOUT_CODES = ("startup_failed", "timeout", "poll_unreadable", "handoff_timeout",
                  "execution_timeout")
_WAITING_CODES = ("denied_deferred", "admission_denied", "admission_unavailable",
                  "binding_failed", "provider_retry", "usage_hold")


def helper_phase(u: dict) -> str:
    """The UI phase for a helper unit (GAP_C vocabulary) when the coordinator
    didn't send one. Never the bare word 'failed'."""
    if u.get("phase"):
        return str(u["phase"])
    st, rc = u.get("status") or "", u.get("reason_code") or ""
    reason = str(u.get("reason") or "").lower()
    if st == "pending":
        return "queued"
    if st == "deferred":
        return "waiting_provider" if (u.get("next_eligible") or "quota" in reason
                                      or "defer" in reason or rc in _WAITING_CODES) else "queued"
    if st == "running":
        return "executing"
    if st == "timed_out" or (st == "failed" and rc in _TIMEOUT_CODES):
        return "timed_out"
    if st in ("done", "delivered"):
        return "completed"
    if st in ("skipped", "cancelled"):
        return "cancelled"
    if st == "failed":
        return "error"
    return st or "unknown"


class ControlCenter:
    def __init__(self, db, secrets_fn: Callable[[], set] = lambda: set(),
                 clock: Callable[[], float] = time.time):
        self._asking: dict[str, tuple] = {}      # idempotency keys being stored now: (hash, who)
        self.db = db
        self.clock = clock
        self._secrets_fn = secrets_fn
        self._secrets: tuple[float, set] = (0.0, set())
        self._rate: dict[str, list[float]] = {}
        self._rlock = threading.Lock()
        self._listeners: list[Callable[[int], None]] = []
        # called with (action row, status, result) after a coordinator reports an action
        # (slot_pool.py finishes a slot move on its slot_release); errors are swallowed
        self._report_hooks: list[Callable[[dict, str, dict], None]] = []
        # owner_acts.may_go: asked inside the claim, for each act of the watching Owner (None = none goes)
        self.owner_act_check: Optional[Callable] = None
        for sql in SCHEMA:
            db.execute(sql)
        cols = {r["name"] for r in db.query("PRAGMA table_info(cc_op_sessions)")}
        if "key_fp" not in cols:                 # v0.181.319: the key a session signed in with
            db.execute("ALTER TABLE cc_op_sessions ADD COLUMN key_fp TEXT DEFAULT ''")
        cols = {r["name"] for r in db.query("PRAGMA table_info(cc_actions)")}
        if "req_hash" not in cols:               # v0.181.371: what was asked under the key
            db.execute("ALTER TABLE cc_actions ADD COLUMN req_hash TEXT")
        if not any(r["name"] == "facts" for r in db.query("PRAGMA table_info(cc_alerts)")):
            db.execute("ALTER TABLE cc_alerts ADD COLUMN facts TEXT")   # v0.181.407: alert_ways.FACTS

    # ------------------------------------------------------------------ plumbing

    @contextlib.contextmanager
    def _tx(self):
        """One immediate transaction on Foundry's connection."""
        t0 = time.monotonic()
        with self.db._lock:
            t1 = time.monotonic()
            conn = self.db._conn
            if conn.in_transaction:
                conn.commit()
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.rollback()
                raise
            conn.commit()
        note = getattr(self.db, "note_slow", None)
        if note is not None:
            note("control center transaction", t0, t1)

    def reading(self) -> "ControlCenter":
        """This control center with its reads on the database's second, read-only
        connection (v0.181.138), for a page that only reads and runs on a worker
        thread. Everything in Foundry shares one connection behind one lock: the
        overview read every task of the window on the event loop (3.1 s held, a
        4.9 s freeze of every stream) and the graph did the same with the request
        log. Writes, if a read path makes any, still go to the main connection."""
        reader = getattr(self.db, "reader", None)
        if reader is None:
            return self
        twin = copy.copy(self)
        twin.db = reader()
        return twin

    @staticmethod
    def _rows(conn, sql, args=()) -> list[dict]:
        cur = conn.execute(sql, tuple(args))
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]

    def _feed(self, conn, kind: str, project: str, session: str, entity: str) -> int:
        cur = conn.execute("INSERT INTO cc_feed (ts, kind, project_id, session_id, entity_id) "
                           "VALUES (?,?,?,?,?)", (self.clock(), kind, project or "",
                                                  session or "", entity))
        return cur.lastrowid

    def add_listener(self, fn: Callable[[int], None]) -> None:
        self._listeners.append(fn)

    def _notify(self) -> None:
        seq = self.last_seq()
        for fn in list(self._listeners):
            try:
                fn(seq)
            except Exception:                                    # noqa: BLE001
                pass

    def last_seq(self) -> int:
        r = self.db.query_one("SELECT MAX(seq) AS m FROM cc_feed")
        return int((r or {}).get("m") or 0)

    # ------------------------------------------------------------------ settings

    def settings(self) -> dict:
        out = dict(DEFAULTS)
        for r in self.db.query("SELECT key, value FROM cc_settings"):
            if r["key"] in DEFAULTS:
                v = _uj(r["value"])
                if v is not None:
                    out[r["key"]] = v
        return out

    def update_settings(self, patch: dict, actor: str) -> dict:
        cur = self.settings()
        changed = {}
        for k, v in (patch or {}).items():
            if k not in DEFAULTS:
                raise ControlError(f"unknown setting {k!r}")
            if isinstance(DEFAULTS[k], bool):
                if not isinstance(v, bool):              # "false" is a text, not a no
                    raise ControlError(f"{k} must be true or false")
            else:
                try:
                    v = int(v)
                except (TypeError, ValueError, OverflowError):
                    raise ControlError(f"{k} must be a number") from None
                lo, hi = SETTING_LIMITS.get(k, (0, 10 ** 9))
                if not lo <= v <= hi:
                    raise ControlError(f"{k} must be between {lo} and {hi}")
            if cur.get(k) != v:
                changed[k] = v
        for k, v in changed.items():
            self.db.execute("INSERT INTO cc_settings (key, value) VALUES (?,?) ON CONFLICT(key) "
                            "DO UPDATE SET value=excluded.value", (k, _j(v)))
        if changed:
            self.db.log_event("info", "control", f"control-center settings changed by {actor}: "
                                                 + ", ".join(f"{k}={v}" for k, v in changed.items()))
        return self.settings()

    # ------------------------------------------------------------------ redaction

    def _redactor(self):
        from foundry_training.redact import Redactor, SecretsUnknown, fresh, newest
        now = self.clock()
        if not fresh(self._secrets[1], now - self._secrets[0]):
            try:
                # the last list that could be read; with none yet the sender keeps it and tries again
                self._secrets = (now, newest(self._secrets_fn, self._secrets[1] if self._secrets[0] else None))
            except SecretsUnknown as e:
                raise ControlError(f"not taken in: {e}", "secrets_unknown", 503) from None
        if getattr(self._secrets[1], "missing", ""):
            from . import clean_again
            clean_again.mark_from_now(self.db)       # v0.181.430: these rows are cleaned once more
        return Redactor(self._secrets[1])

    def redact(self, obj):
        out, _ = self._redactor().obj(obj)
        return out

    # ------------------------------------------------------------------ ingest

    @_storing
    def heartbeat(self, payload: dict, client: dict, transport: Optional[dict] = None) -> dict:
        """`transport` (v0.181.354, fix R354-3): {scheme, loopback} as the route saw the
        socket (slot_pool.transport_facts), kept in the source's detail; never from the
        payload."""
        src = payload.get("source") or {}
        sid = _s(src.get("id"), 120)
        kind = _s(src.get("kind"), 20)
        if not sid or kind not in SOURCE_KINDS:
            raise ControlError("heartbeat needs source.id and source.kind (bridge|coordinator|"
                               "client)")
        detail = self.redact({k: payload.get(k) for k in (
            "kilo", "coordinator_owner", "projects", "sessions_tracked", "tick", "uptime_s",
            "backoff_s", "errors", "capture_boundary", "event_stream", "monotonic_s",
            "contract", "coordinator_version", "foundry_version", "boot_id", "store_schema",
            "features", "overall", "client_version", "manager_version", "tracks", "prep_queue",
            "orders", "watch_log", "board", "slot_pool", "studio_edits", "games", "quality", "grades",
            "examples", "software", "fixed_tasks",
            # v0.181.337: slots a gate holds or a track is bound to (Access → Machines)
            "slot_use")
            if payload.get(k) is not None})
        if isinstance(payload.get("checks"), list):
            # the coordinator's background project checks (verify / closeout), bounded
            detail["checks"] = [
                {"project": _s(r.get("project"), 120), "task": _s(r.get("task"), 120),
                 "kind": _s(r.get("kind"), 20), "head": _s(r.get("head"), 40),
                 "seconds": int(_f(r.get("seconds")) or 0),
                 "checks": [{"name": _s(c.get("name"), 60), "state": _s(c.get("state"), 30),
                             "seconds": int(_f(c.get("seconds")) or 0),
                             **{k: int(_f(c.get(k))) for k in ("done", "total", "pass", "fail",
                                                                "cached")
                                if _f(c.get(k)) is not None and _f(c.get(k)) >= 0}}
                            for c in (r.get("checks") or [])[:12] if isinstance(c, dict)]}
                for r in payload["checks"][:20] if isinstance(r, dict)]
        if kind == "client":
            # the stack summary a Foundry Client reports: bounded fields, no free text
            comps = payload.get("components")
            detail["components"] = [
                {k: (_s(c.get(k), 300) if isinstance(c.get(k), str) else c.get(k))
                 for k in ("name", "label", "state", "detail", "enabled", "want", "pid",
                           "uptime_s", "restarts", "pending_restart") if k in c}
                for c in comps if isinstance(c, dict)][:12] if isinstance(comps, list) else []
            # v0.181.312: this machine against the recommended specs (machine_specs.py)
            if isinstance(payload.get("specs"), dict):
                from .machine_specs import summary as _spec_summary
                detail["specs"] = _spec_summary(payload["specs"])
            # v0.181.411: its disks and what takes the room (disks.py)
            if isinstance(payload.get("disk"), list):
                from .disks import clean_report
                detail["disk"] = clean_report(payload["disk"], self.clock())
            # v0.181.414: the old update copies there, and which of them may go
            if isinstance(payload.get("cleanup"), list):
                from .disks import clean_cleanup
                detail["cleanup"] = clean_cleanup(payload["cleanup"], self.clock())
            # Team Lead 5: the MCP servers Kilo can see here and the service registry
            mcp = payload.get("mcp")
            detail["mcp"] = [
                {"name": _s(m.get("name"), 80), "type": _s(m.get("type"), 12),
                 "enabled": bool(m.get("enabled")),
                 "available": m.get("available") if isinstance(m.get("available"), bool) else None,
                 "detail": _s(m.get("detail"), 160), "target": _s(m.get("target"), 120)}
                for m in mcp if isinstance(m, dict)][:40] if isinstance(mcp, list) else []
            svs = payload.get("services")
            detail["services"] = [
                {**{k: _s(x.get(k), 80) for k in ("name", "label", "kind", "check", "provider",
                                                  "component", "status", "component_state")
                    if isinstance(x.get(k), str)},
                 "detail": _s(x.get("detail"), 200), "note": _s(x.get("note"), 160),
                 "enabled": x.get("enabled") if isinstance(x.get("enabled"), bool) else None,
                 "needed_by": [_s(n, 20) for n in (x.get("needed_by") or [])][:8]}
                for x in svs if isinstance(x, dict)][:30] if isinstance(svs, list) else []
            detail["config_problems"] = [_s(x, 300) for x in (payload.get("config_problems") or [])
                                         if isinstance(x, str)][:20]
            detail["events"] = [{"ts": _f(e.get("ts")), "component": _s(e.get("component"), 40),
                                 "text": _s(e.get("text"), 300)}
                                for e in (payload.get("events") or []) if isinstance(e, dict)][-20:]
        if src.get("boot_id") and not detail.get("boot_id"):
            detail["boot_id"] = _s(src.get("boot_id"), 64)
        feats = source_features(payload)
        if feats is not None:
            # normalized from `features` or `capabilities` (either name)
            detail["features"] = [_s(f, 60) for f in feats][:64]
        # `projects` is a list of ids, or {pid: status} from a coordinator that
        # reports project pause status: the ids stay in detail, statuses get a row
        statuses: dict[str, dict] = {}
        rawp = payload.get("projects")
        if isinstance(rawp, dict):
            allowed = client.get("projects") or []
            for pid, v in list(rawp.items())[:200]:
                pid = _s(pid, 120)
                if not pid or (allowed and pid not in allowed):
                    continue
                stt = project_status(v)
                if stt is not None:
                    statuses[pid] = stt
            detail["projects"] = [_s(p, 120) for p in rawp if not allowed or p in allowed][:200]
        # the coordinator's own heartbeat reports the same status as {pid: status}
        # under `project_pause` (the bridge sends `project_pause` observations)
        rawpp = payload.get("project_pause")
        if isinstance(rawpp, dict):
            allowed = client.get("projects") or []
            for pid, v in list(rawpp.items())[:200]:
                pid = _s(pid, 120)
                if not pid or (allowed and pid not in allowed):
                    continue
                stt = project_status(v)
                if stt is not None:
                    statuses[pid] = stt
        allowed = client.get("projects") or []
        user_key = bool(client.get("owner_limited")) and bool(allowed)
        if user_key:
            # v0.181.322: a user's key reports only its projects (list form too); admins'
            # keys keep what they had
            if isinstance(detail.get("projects"), list):
                detail["projects"] = [p for p in detail["projects"] if p in allowed]
            for k in self._PER_PROJECT + ("slot_pool", "fixed_tasks"):
                if isinstance(detail.get(k), dict):
                    detail[k] = {p: x for p, x in detail[k].items() if p in allowed}
            if isinstance(detail.get("checks"), list):
                detail["checks"] = [x for x in detail["checks"] if x.get("project") in allowed]
            for k in ("watch_log", "kilo", "coordinator_owner"):
                detail.pop(k, None)        # router-wide blocks
            detail["user_key"] = True      # read by the views and the coordinator watchdog
        if isinstance(transport, dict):
            detail["transport"] = {
                "scheme": "https" if transport.get("scheme") == "https" else "http",
                "loopback": transport.get("loopback") is True}
        now = self.clock()
        server_version = _server_version()
        compat, why = compat_state(payload, server_version)
        detail["compat"] = {"state": compat, "reason": why, "server_version": server_version,
                            "checked_ts": now}
        with self._tx() as c:
            if user_key:
                # in the transaction, so a source made by another key meanwhile is not taken
                row = c.execute("SELECT client_id FROM cc_sources WHERE source_id=?",
                                (sid,)).fetchone()
                cid = str(client.get("client_id") or "")
                if row is not None and (row[0] or "") != cid:
                    raise ControlError(f"source {sid} reports for another client key",
                                       "forbidden", 403)
                n = c.execute("SELECT COUNT(*) FROM cc_sources WHERE client_id=? AND "
                              "last_seen > ?", (cid, self.clock() - 3600)).fetchone()[0]
                if row is None and n >= self.MAX_USER_SOURCES:
                    raise ControlError(f"a user's key reports at most {self.MAX_USER_SOURCES} "
                                       "sources", "too_many", 429)
            c.execute("INSERT INTO cc_sources (source_id, kind, client_id, version, host, "
                      "capabilities, detail, first_seen, last_seen, last_source_ts) "
                      "VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(source_id) DO UPDATE SET "
                      "kind=excluded.kind, client_id=excluded.client_id, version=excluded.version, "
                      "host=excluded.host, capabilities=excluded.capabilities, "
                      "detail=excluded.detail, last_seen=excluded.last_seen, "
                      "last_source_ts=excluded.last_source_ts",
                      (sid, kind, _s(client.get("client_id"), 80), _s(src.get("version"), 40),
                       _s(src.get("host"), 80), _j(self.redact(src.get("capabilities") or {})),
                       _j(detail), now, now, _f(payload.get("sent_ts"))))
            seq = self._feed(c, "source", "", "", sid)
            c.execute("UPDATE cc_sources SET seq=? WHERE source_id=?", (seq, sid))
            for pid, stt in statuses.items():
                self._put_project_status(c, pid, self.redact(stt), sid,
                                         _f(payload.get("sent_ts")), now)
        self._resolve(f"stale:{sid}", "heartbeat received again")
        if (compat == "refuse" or (compat == "warn" and "version" in why)) and not user_key:
            sev = "high" if compat == "refuse" else "warning"
            cur = self.db.query_one("SELECT severity FROM cc_alerts WHERE dedupe_key=? AND status "
                                    "IN ('new','acknowledged')", (f"version_mismatch:{sid}",))
            if cur and cur["severity"] != sev:
                # warn <-> refuse is a different problem: re-raise at the new severity
                self._resolve(f"version_mismatch:{sid}", f"version gate now {compat}")
            self.raise_alert(f"version_mismatch:{sid}", "version_mismatch", sev,
                             f"{kind} {sid}: version gate {compat}", why, {})
        else:
            self._resolve(f"version_mismatch:{sid}", "versions compatible again")
        kilo = detail.get("kilo") or {}
        if kind == "bridge":
            if kilo and kilo.get("ok") is False:
                self.raise_alert(f"kilo_unreachable:{sid}", "source_stale", "high",
                                 "Kilo API unreachable from the workstation bridge",
                                 _s(kilo.get("error"), 300), {})
            elif kilo.get("ok"):
                self._resolve(f"kilo_unreachable:{sid}", "Kilo reachable again")
            owner = detail.get("coordinator_owner") or {}
            beat = _f(owner.get("beat_ts"))
            if owner.get("present") and beat is not None and now - beat > \
                    self.settings()["coordinator_expiry_s"]:
                self.raise_alert(f"owner_stale:{sid}", "source_stale", "high",
                                 "Coordinator loop stopped heart-beating its own store",
                                 f"observed by {sid}: last engine beat {int(now - beat)}s ago "
                                 f"(owner {owner.get('id') or '?'})", {})
            elif owner.get("present") and beat is not None:
                self._resolve(f"owner_stale:{sid}", "engine beat fresh again")
        self._notify()
        return {"ok": True, "contract": CONTRACT, "server_ts": now, "compat": compat,
                "compat_reason": why, "server_version": server_version}

    MAX_USER_SOURCES = 4      # sources one user's key reports within an hour (v0.181.322)

    def _own_source(self, source_id: str, client: dict) -> bool:
        """Is this source unknown, or last reported by the same client key? (Asked for a
        user's key only; a source with no client id is not its own.)"""
        if not source_id:
            return True
        r = self.db.query_one("SELECT client_id FROM cc_sources WHERE source_id=?", (source_id,))
        return r is None or (r.get("client_id") or "") == str(client.get("client_id") or "")

    # observations whose row is found by its own id (a limited key never moves or rewrites
    # another project's row: v0.181.322): type -> (table, id column, field, length)
    _ROW_IDS = {"session": ("cc_sessions", "session_id", "id", 160),
                "message": ("cc_messages", "message_id", "id", 160),
                "part": ("cc_parts", "part_id", "id", 160),
                "pending": ("cc_pending", "request_id", "request_id", 160),
                "lane_unit": ("cc_lane_units", "unit_id", "unit_id", 60),
                "artifact": ("cc_artifacts", "artifact_id", "artifact_id", 80),
                "build_run": ("cc_build_runs", "run_id", "run_id", 200),
                "coord_event": ("cc_coord_events", "event_id", "event_id", 80)}

    def _foreign(self, c, t: str, o: dict) -> bool:
        """Does the observation name a row (or a session) another project holds?"""
        pid = _s(o.get("project_id"), 120)

        def other(table, col, val):
            if not val:
                return False
            r = c.execute(f"SELECT project_id FROM {table} WHERE {col}=?", (val,)).fetchone()
            return r is not None and (r[0] or "") != pid    # a row with no project too
        spec = self._ROW_IDS.get(t)
        if spec and other(spec[0], spec[1], _s(o.get(spec[2]), spec[3])):
            return True
        if t == "session":
            return any(other("cc_sessions", "session_id", _s(o.get(k), 160))
                       for k in ("parent_id", "parent_session"))
        return other("cc_sessions", "session_id", _s(o.get("session_id"), 160))

    def source_compat(self, source_id: str) -> Optional[str]:
        r = self.db.query_one("SELECT detail FROM cc_sources WHERE source_id=?", (source_id,))
        if not r:
            return None
        return ((_uj(r.get("detail"), {}) or {}).get("compat") or {}).get("state")

    def source_feature_set(self, source_id: str) -> set:
        """What the source declared in its last heartbeat (empty: unknown source
        or a legacy one that declared nothing)."""
        r = self.db.query_one("SELECT detail FROM cc_sources WHERE source_id=?", (source_id,))
        d = (_uj(r.get("detail"), {}) or {}) if r else {}
        return {str(x) for x in (d.get("features") or []) if isinstance(x, str)}

    @_storing
    def ingest(self, batch: dict, client: dict) -> dict:
        if not isinstance(batch, dict) or batch.get("contract") != CONTRACT:
            raise ControlError(f"expected contract {CONTRACT!r}", "contract_mismatch")
        obs = batch.get("observations") or []
        if not isinstance(obs, list) or len(obs) > 2000:
            raise ControlError("observations must be a list of at most 2000 items")
        allowed = client.get("projects") or []
        src = _s((batch.get("source") or {}).get("id"), 120)
        bid = _s(batch.get("batch_id"), 120)
        user_key = bool(client.get("owner_limited")) and bool(allowed)
        if user_key and src and not self._own_source(src, client):
            src = ""                       # v0.181.322: never another key's source
        if bid and src:
            seen = self.db.query_one("SELECT result FROM cc_batches WHERE source_id=? AND "
                                     "batch_id=?", (src, bid))
            if seen:
                return {**(_uj(seen["result"], {}) or {}), "duplicate": True, "batch_id": bid,
                        "server_ts": self.clock()}
        st = self.settings()
        counts: dict[str, int] = {}
        skipped: dict[str, int] = {}
        red = self._redactor()
        derived: list[tuple] = []
        now = self.clock()
        # v0.181.125: the slow part (redaction runs regexes over every string) happens
        # BEFORE the transaction, so the database lock is held for the writes only
        todo: list[tuple] = []
        for o in obs:
            if not isinstance(o, dict):
                continue
            t = o.get("type")
            pid = _s(o.get("project_id"), 120)
            if pid == PLAYBOOK_PROJECT and t == "memory" and client.get("owner_limited"):
                # v0.181.322: a user's key never writes the shared playbook
                skipped["project_not_allowed"] = skipped.get("project_not_allowed", 0) + 1
                continue
            if allowed and pid and pid not in allowed and \
                    not (pid == PLAYBOOK_PROJECT and t == "memory"):
                # the playbook snapshot is cross-project by design: any source
                # allowed to send memory observations may send it
                skipped["project_not_allowed"] = skipped.get("project_not_allowed", 0) + 1
                continue
            if not pid and (allowed or t in PROJECT_SCOPED_TYPES):
                # an empty project id would slip past the allowlist
                skipped["project_id_required"] = skipped.get("project_id_required", 0) + 1
                continue
            fn = getattr(self, f"_in_{str(t).replace('-', '_')}", None)
            if fn is None:
                # unknown future type: counted, never stored blindly
                skipped[f"unknown:{_s(t, 30)}"] = skipped.get(f"unknown:{_s(t, 30)}", 0) + 1
                continue
            todo.append((t, fn, red.obj(o)[0]))
        with self._tx() as c:
            for t, fn, o in todo:
                if user_key and self._foreign(c, str(t).replace("-", "_"), o):
                    skipped["project_mismatch"] = skipped.get("project_mismatch", 0) + 1
                    continue
                # one observation the code cannot take leaves nothing half-written and stops no
                # other; a database that cannot write is another matter
                c.execute("SAVEPOINT observation")
                try:
                    d = fn(c, o, st, now, src)
                except sqlite3.OperationalError:
                    raise
                except Exception:                                # noqa: BLE001
                    c.execute("ROLLBACK TO observation")
                    c.execute("RELEASE observation")
                    skipped[f"invalid:{t}"] = skipped.get(f"invalid:{t}", 0) + 1
                    continue
                c.execute("RELEASE observation")
                if d:
                    derived.extend(d)
                counts[t] = counts.get(t, 0) + 1
            if src:
                c.execute("UPDATE cc_sources SET last_seen=? WHERE source_id=?", (now, src))
            if bid and src:
                c.execute("INSERT OR IGNORE INTO cc_batches (source_id, batch_id, boot_id, ts, "
                          "result) VALUES (?,?,?,?,?)",
                          (src, bid, _s((batch.get("source") or {}).get("boot_id"), 64), now,
                           _j({"ok": True, "accepted": counts, "skipped": skipped})))
                c.execute("DELETE FROM cc_batches WHERE source_id=? AND batch_id NOT IN (SELECT "
                          "batch_id FROM cc_batches WHERE source_id=? ORDER BY ts DESC LIMIT ?)",
                          (src, src, BATCH_MEMORY))
        for args in derived:
            if args[0] == "raise":
                self.raise_alert(*args[1:])
            else:
                self._resolve(*args[1:])
        self._notify()
        out = {"ok": True, "accepted": counts, "skipped": skipped, "server_ts": now}
        if bid:
            out["batch_id"] = bid
        return out

    # each _in_<type>(conn, obs, settings, now, source) -> derived alert ops

    def _in_session(self, c, o, st, now, src):
        sid = _s(o.get("id"), 160)
        if not sid:
            raise ValueError("session id")
        old = self._rows(c, "SELECT * FROM cc_sessions WHERE session_id=?", (sid,))
        old = old[0] if old else {}
        status = o.get("status") or {}
        data = dict(_uj(old.get("data"), {}) or {})
        for k in ("archived", "kilo_status", "coordinator", "model_seen", "directory_hash",
                  "summary", "share", "revert", "time", "unavailable", "capture_boundary"):
            if o.get(k) is not None:
                data[k] = o[k]
        row = {
            "project_id": _s(o.get("project_id") or old.get("project_id"), 120),
            "task_id": _s(o.get("task_id") or old.get("task_id"), 120),
            "run_id": _s(o.get("run_id") or old.get("run_id"), 120),
            "role": _s(o.get("role") or old.get("role"), 40),
            "phase": _s(o.get("phase") or old.get("phase"), 40),
            "attempt": int(o.get("attempt") or old.get("attempt") or 0),
            "parent_id": _s(o.get("parent_id") or old.get("parent_id"), 160),
            "title": _s(o.get("title") or old.get("title"), 200),
            "agent": _s(o.get("agent") or old.get("agent"), 80),
            "model": _s((o.get("model") or {}).get("id") or old.get("model"), 120),
            "provider": _s((o.get("model") or {}).get("provider") or old.get("provider"), 80),
            "status": _s(status.get("value") or old.get("status"), 30),
            "status_source": _s(status.get("source") or old.get("status_source"), 80),
            "status_ts": _f(status.get("observed_ts")) or old.get("status_ts"),
            "created_ts": _f(o.get("created_ts")) or old.get("created_ts"),
            "ended_ts": _f(o.get("ended_ts")) or old.get("ended_ts"),
            "outcome": _s(o.get("outcome") or old.get("outcome"), 40),
            "last_activity_ts": max(_f(o.get("last_activity_ts")) or 0,
                                    old.get("last_activity_ts") or 0) or None,
            "updated_ts": now, "data": _j(data),
        }
        same = bool(old) and all(old.get(k) == v for k, v in row.items()
                                 if k not in ("updated_ts", "status_ts"))
        # an unchanged re-send (bridge restart, retry) writes no feed row: no SSE churn
        row["seq"] = old.get("seq") if same else self._feed(c, "session", row["project_id"], sid, sid)
        cols = ", ".join(row)
        c.execute(f"INSERT INTO cc_sessions (session_id, {cols}) VALUES (?,{','.join('?' * len(row))}) "
                  f"ON CONFLICT(session_id) DO UPDATE SET "
                  + ", ".join(f"{k}=excluded.{k}" for k in row), (sid, *row.values()))
        return []

    def _in_message(self, c, o, st, now, src):
        mid = _s(o.get("id"), 160)
        sid = _s(o.get("session_id"), 160)
        if not mid or not sid:
            raise ValueError("message ids")
        data = {k: o.get(k) for k in ("model_id", "provider_id", "agent", "mode", "tokens",
                                      "cost", "finish", "error", "parent_id", "summary")
                if o.get(k) is not None}
        if isinstance(data.get("error"), (dict, list, str)):
            data["error"] = _cap(_j(data["error"]) if not isinstance(data["error"], str)
                                 else data["error"], 4000)[0]
        prev = self._rows(c, "SELECT role, completed_ts, data, seq FROM cc_messages WHERE "
                             "message_id=?", (mid,))
        same = bool(prev) and prev[0]["role"] == _s(o.get("role"), 20) and \
            prev[0]["completed_ts"] == _f(o.get("completed_ts")) and prev[0]["data"] == _j(data)
        seq = prev[0]["seq"] if same else self._feed(c, "message", o.get("project_id"), sid, mid)
        c.execute("INSERT INTO cc_messages (message_id, session_id, project_id, role, created_ts, "
                  "completed_ts, data, seq) VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(message_id) DO "
                  "UPDATE SET role=excluded.role, completed_ts=excluded.completed_ts, "
                  "data=excluded.data, seq=excluded.seq, created_ts=COALESCE(cc_messages."
                  "created_ts, excluded.created_ts)",
                  (mid, sid, _s(o.get("project_id"), 120), _s(o.get("role"), 20),
                   _f(o.get("created_ts")), _f(o.get("completed_ts")), _j(data), seq))
        c.execute("UPDATE cc_sessions SET last_activity_ts=MAX(COALESCE(last_activity_ts,0), ?) "
                  "WHERE session_id=?", (_f(o.get("completed_ts")) or _f(o.get("created_ts")) or 0,
                                         sid))
        return []

    def _in_part(self, c, o, st, now, src):
        pid_ = _s(o.get("id"), 160)
        sid = _s(o.get("session_id"), 160)
        if not pid_ or not sid:
            raise ValueError("part ids")
        kind = o.get("kind") if o.get("kind") in PART_KINDS else "unknown"
        data: dict = {"raw_type": _s(o.get("raw_type"), 40),
                      "time": {k: _f((o.get("time") or {}).get(k)) for k in ("start", "end")}}
        text = ""
        if kind in ("text", "reasoning"):
            if kind == "reasoning" and not st["collect_reasoning"]:
                data["withheld"] = "reasoning collection is off in control-center settings"
            else:
                text, cut = _cap(o.get("text"), int(st["max_part_chars"]))
                data["truncated"] = cut
                data["full_chars"] = len(str(o.get("text") or ""))
            if kind == "reasoning":
                data["provider_label"] = _s(o.get("provider_label"), 80)
        elif kind == "tool":
            tool = o.get("tool") or {}
            n = int(st["max_tool_chars"])
            inp, cut_in = _cap(_j(tool.get("input")) if not isinstance(tool.get("input"), str)
                               else tool.get("input"), n)
            out_raw = tool.get("output")
            if not st["collect_tool_output"]:
                out, cut_out = "", False
                data["output_withheld"] = "tool output collection is off"
            else:
                out, cut_out = _cap(out_raw if isinstance(out_raw, str) or out_raw is None
                                    else _j(out_raw), n)
            data["tool"] = {"name": _s(tool.get("name"), 120), "call_id": _s(tool.get("call_id"), 120),
                            "status": _s(tool.get("status"), 20), "title": _s(tool.get("title"), 300),
                            "input": inp, "input_truncated": cut_in, "output": out,
                            "output_truncated": cut_out, "error": _cap(tool.get("error"), 4000)[0],
                            "mcp_server": _s(tool.get("mcp_server"), 80),
                            "child_session": _s(tool.get("child_session"), 160)}
            text = f"{data['tool']['name']} {data['tool']['title']} {_cut(inp, 2000)} {_cut(out, 4000)}"
        else:
            for k in ("tokens", "cost", "reason", "attempt", "error", "files", "filename",
                      "mime", "agent", "description", "prompt", "hash", "auto"):
                if o.get(k) is not None:
                    data[k] = o[k] if not isinstance(o[k], str) else _cap(o[k], 4000)[0]
            if kind in ("retry", "error"):
                text = _s(o.get("error") or o.get("text"), 4000)
        prev = self._rows(c, "SELECT kind, text, data, seq FROM cc_parts WHERE part_id=?", (pid_,))
        same = bool(prev) and prev[0]["kind"] == kind and prev[0]["text"] == text and \
            prev[0]["data"] == _j(data)
        seq = prev[0]["seq"] if same else self._feed(c, "part", o.get("project_id"), sid, pid_)
        ts = _f(o.get("ts")) or data["time"].get("start") or now
        c.execute("INSERT INTO cc_parts (part_id, message_id, session_id, project_id, kind, ts, text, "
                  "data, seq, received_ts) VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(part_id) DO "
                  "UPDATE SET kind=excluded.kind, text=excluded.text, data=excluded.data, "
                  "seq=excluded.seq, received_ts=excluded.received_ts",
                  (pid_, _s(o.get("message_id"), 160), sid, _s(o.get("project_id"), 120), kind, ts,
                   text, _j(data), seq, now))
        c.execute("UPDATE cc_sessions SET last_activity_ts=MAX(COALESCE(last_activity_ts,0), ?) "
                  "WHERE session_id=?", (data["time"].get("end") or ts, sid))
        return []

    def _snapshot(self, c, kind, o, data, now):
        pid, sid = _s(o.get("project_id"), 120), _s(o.get("session_id"), 160)
        scope = _s(o.get("scope") or ("session" if sid else "workspace"), 40)
        h = _hash(data)
        last = self._rows(c, "SELECT id, hash FROM cc_snapshots WHERE kind=? AND project_id=? AND "
                             "session_id=? AND scope=? ORDER BY id DESC LIMIT 1",
                          (kind, pid, sid, scope))
        src_ts = _f(o.get("observed_ts")) or now
        if last and last[0]["hash"] == h:
            c.execute("UPDATE cc_snapshots SET confirmed_ts=? WHERE id=?", (src_ts, last[0]["id"]))
            return None
        cur = c.execute("INSERT INTO cc_snapshots (kind, project_id, session_id, scope, hash, data, "
                        "source_ts, received_ts, confirmed_ts) VALUES (?,?,?,?,?,?,?,?,?)",
                        (kind, pid, sid, scope, h, _j(data), src_ts, now, src_ts))
        self._feed(c, "snapshot", pid, sid, str(cur.lastrowid))
        return cur.lastrowid

    def _in_todo(self, c, o, st, now, src):
        items = []
        for i in (o.get("items") or [])[:200]:
            if isinstance(i, dict):
                items.append({"id": _s(i.get("id"), 80), "content": _s(i.get("content"), 1000),
                              "status": _s(i.get("status"), 30), "priority": _s(i.get("priority"), 20)})
        self._snapshot(c, "todo", o, {"items": items, "source": _s(o.get("source"), 80)}, now)
        return []

    def _in_mcp(self, c, o, st, now, src):
        servers = []
        for s in (o.get("servers") or [])[:200]:
            if isinstance(s, dict):
                servers.append({k: s.get(k) for k in ("name", "configured_enabled", "status",
                                                      "error", "type", "tool_count", "agents")
                                if s.get(k) is not None})
                if servers[-1].get("error"):
                    servers[-1]["error"] = _s(servers[-1]["error"], 400)
        self._snapshot(c, "mcp", o, {"servers": servers, "source": _s(o.get("source"), 80),
                                     "status_endpoint": o.get("status_endpoint")}, now)
        return []

    def _in_memory(self, c, o, st, now, src):
        """The coordinator's project memory snapshot (memory/manager.py snapshot):
        files, entries (bounded), per-session slices, recent notes."""
        ents = []
        for e in (o.get("entries") or [])[:3000]:
            if isinstance(e, dict):
                ents.append({"entry_id": _s(e.get("entry_id"), 40), "file": _s(e.get("file"), 120),
                             "heading": _s(e.get("heading"), 300), "ord": int(e.get("ord") or 0),
                             "text": _s(e.get("text"), 1200), "hash": _s(e.get("hash"), 40),
                             "tags": [_s(t, 80) for t in (e.get("tags") or [])[:24]
                                      if isinstance(t, str)]})
        sl = []
        for s_ in (o.get("slices") or [])[:40]:
            if isinstance(s_, dict):
                sl.append({"session_id": _s(s_.get("session_id"), 160),
                           "task_id": _s(s_.get("task_id"), 120), "role": _s(s_.get("role"), 30),
                           "track": _s(s_.get("track"), 80), "ts": _f(s_.get("ts")),
                           "prompts": int(s_.get("prompts") or 0), "tokens": int(s_.get("tokens") or 0),
                           "budget": int(s_.get("budget") or 0), "hash": _s(s_.get("hash"), 40),
                           "live": bool(s_.get("live")), "status": _s(s_.get("status"), 30),
                           "entries": [{"file": _s(x.get("file"), 120),
                                        "heading": _s(x.get("heading"), 300),
                                        "hash": _s(x.get("hash"), 40), "why": _s(x.get("why"), 60)}
                                       for x in (s_.get("entries") or [])[:200] if isinstance(x, dict)]})
        notes = [{k: (_s(n.get(k), 300) if isinstance(n.get(k), str) else n.get(k))
                  for k in ("task_id", "session_id", "actor", "file", "heading", "status", "detail",
                            "sha", "ts")} for n in (o.get("notes") or [])[:30] if isinstance(n, dict)]
        files = [{"file": _s(f.get("file"), 120), "entries": int(f.get("entries") or 0),
                  "hash": _s(f.get("hash"), 40), "indexed_ts": _f(f.get("indexed_ts")),
                  "size": int(f.get("size") or 0)}
                 for f in (o.get("files") or [])[:500] if isinstance(f, dict)]
        data = {"dir": _s(o.get("dir"), 80) or "docs/memory",
                "enabled": bool(o.get("enabled", True)),
                "fingerprint": _s(o.get("fingerprint"), 40),
                "files": files, "entries": ents, "slices": sl, "notes": notes}
        if isinstance(o.get("search_tool"), dict):      # v0.181.428: the sessions' own search
            data["search_tool"] = {"on": bool(o["search_tool"].get("on")),
                                   "why": _s(o["search_tool"].get("why"), 300)}
        if isinstance(o.get("care"), dict):             # v0.181.428: notes to look at (memory/care.py)
            care, note = o["care"], lambda x: {k: _s((x if isinstance(x, dict) else {}).get(k), 300)
                                               for k in ("file", "heading", "text")}
            data["care"] = {
                "ts": _f(care.get("ts")), "error": _s(care.get("error"), 300), "notes": int(care.get("notes") or 0),
                "doubles_total": int(care.get("doubles_total") or 0), "gone_total": int(care.get("gone_total") or 0),
                "doubles": [{"drop": note(x.get("drop")), "keep": note(x.get("keep")), "why": _s(x.get("why"), 80)}
                            for x in (care.get("doubles") or [])[:100] if isinstance(x, dict)],
                "gone": [{"note": note(x.get("note")), "files": [_s(f, 200) for f in (x.get("files") or [])[:5]]}
                         for x in (care.get("gone") or [])[:100] if isinstance(x, dict)]}
        if o.get("candidates") is not None:
            # the playbook snapshot (project @playbook): promotion candidates
            data["candidates"] = [
                {"key": _s(cd.get("key"), 120), "kind": _s(cd.get("kind"), 20),
                 "count": int(cd.get("count") or 0), "threshold": int(cd.get("threshold") or 0),
                 "projects": [_s(x, 80) for x in (cd.get("projects") or [])[:20]],
                 "status": _s(cd.get("status"), 20), "decision_id": _s(cd.get("decision_id"), 60),
                 "file": _s(cd.get("file"), 120), "heading": _s(cd.get("heading"), 200),
                 "draft": _s(cd.get("draft"), 400), "last_ts": _f(cd.get("last_ts"))}
                for cd in (o.get("candidates") or [])[:30] if isinstance(cd, dict)]
        if sl:
            # playbook slices carry the receiving project per session
            for s_, raw in zip(data["slices"], (o.get("slices") or [])[:40]):
                if isinstance(raw, dict) and raw.get("project_id"):
                    s_["project_id"] = _s(raw.get("project_id"), 120)
        self._snapshot(c, "memory", o, data, now)
        return []

    def _in_capabilities(self, c, o, st, now, src):
        self._snapshot(c, "capabilities", o, {"items": o.get("items") or {},
                                               "source": _s(o.get("source"), 80)}, now)
        return []

    def _in_config(self, c, o, st, now, src):
        # an allowlisted projection made by the bridge; stored as-is after redaction
        proj = {k: o.get(k) for k in ("agents", "models", "mcp", "subagent_depth",
                                      "enabled_providers", "kilo_version") if o.get(k) is not None}
        self._snapshot(c, "config", o, proj, now)
        return []

    def _in_pending(self, c, o, st, now, src):
        rid = _s(o.get("request_id"), 160)
        kind = o.get("kind")
        if not rid or kind not in ("question", "permission"):
            raise ValueError("pending")
        data = {k: o.get(k) for k in ("questions", "permission", "patterns", "tool", "always",
                                      "metadata", "blocking", "agent") if o.get(k) is not None}
        status = "resolved" if o.get("resolved") else "open"
        old = self._rows(c, "SELECT status, data, seq FROM cc_pending WHERE request_id=?", (rid,))
        same = bool(old) and old[0]["status"] == status and (status != "open" or
                                                             old[0]["data"] == _j(data))
        seq = old[0]["seq"] if same else self._feed(c, "pending", o.get("project_id"),
                                                    o.get("session_id"), rid)
        c.execute("INSERT INTO cc_pending (request_id, kind, project_id, task_id, session_id, status, "
                  "data, created_ts, resolved_ts, seq) VALUES (?,?,?,?,?,?,?,?,?,?) ON "
                  "CONFLICT(request_id) DO UPDATE SET status=excluded.status, data=CASE WHEN "
                  "excluded.status='open' THEN excluded.data ELSE cc_pending.data END, "
                  "resolved_ts=excluded.resolved_ts, seq=excluded.seq, "
                  "task_id=COALESCE(NULLIF(excluded.task_id,''), cc_pending.task_id)",
                  (rid, kind, _s(o.get("project_id"), 120), _s(o.get("task_id"), 120),
                   _s(o.get("session_id"), 160), status, _j(data),
                   _f(o.get("created_ts")) or now, now if status == "resolved" else None, seq))
        if status == "open":
            q = data.get("questions") or []
            first = (q[0] or {}).get("question") if q and isinstance(q[0], dict) else ""
            title = (f"Question from {o.get('task_id') or o.get('session_id')}" if kind == "question"
                     else f"Permission request: {data.get('permission') or 'tool'}")
            return [("raise", f"pending:{rid}", kind, "critical", title,
                     _s(first or ", ".join(map(str, data.get("patterns") or [])), 500),
                     {"project_id": o.get("project_id"), "task_id": o.get("task_id"),
                      "session_id": o.get("session_id"), "request_id": rid})]
        if old and old[0]["status"] == "open":
            applied = self._rows(c, "SELECT action_id FROM cc_actions WHERE request_id=? AND "
                                    "status='applied'", (rid,))
            return [("resolve", f"pending:{rid}",
                     "answered through the control center" if applied else
                     "no longer pending in Kilo (answered elsewhere, cancelled or replaced)",
                     "answered" if applied else "resolved")]
        return []

    def _in_task(self, c, o, st, now, src):
        pid, tid = _s(o.get("project_id"), 120), _s(o.get("task_id"), 120)
        if not pid or not tid:
            raise ValueError("task ids")
        state = _s(o.get("state"), 30)
        old = self._rows(c, "SELECT state, data, seq FROM cc_tasks WHERE project_id=? AND "
                            "task_id=?", (pid, tid))
        prev = old[0]["state"] if old else ""
        data = {k: v for k, v in o.items() if k not in ("type", "project_id", "task_id")}
        same = bool(old) and prev == state and old[0]["data"] == _j(data)
        seq = old[0]["seq"] if same else self._feed(c, "task", pid, o.get("session_id"), f"{pid}/{tid}")
        c.execute("INSERT INTO cc_tasks (project_id, task_id, state, data, source_ts, received_ts, seq) "
                  "VALUES (?,?,?,?,?,?,?) ON CONFLICT(project_id, task_id) DO UPDATE SET "
                  "state=excluded.state, data=excluded.data, source_ts=excluded.source_ts, "
                  "received_ts=excluded.received_ts, seq=excluded.seq",
                  (pid, tid, state, _j(data), _f(o.get("source_ts")), now, seq))
        out = []
        ref = {"project_id": pid, "task_id": tid, "session_id": o.get("session_id") or ""}
        # the coordinator's situation says who has to act (foundry_coordinator.situation);
        # a model review or a Lead repair is not a "needs you" alert (Victor 2026-11-08:
        # "if its awaiting human, then that means a HUMAN must intervene")
        sit = o.get("situation") if isinstance(o.get("situation"), dict) else None
        human = sit is None or sit.get("who") == "human"
        if not human:
            for pre in ("approval", "blocked"):
                for a in self._rows(c, f"SELECT dedupe_key FROM cc_alerts WHERE {_KEY_STARTS} "
                                       "AND status IN ('new','acknowledged')",
                                    (f"{pre}:{pid}:{tid}:",)):
                    out.append(("resolve", a["dedupe_key"],
                                f"no action needed: {_s(sit.get('label'), 120)}", "resolved"))
        if human and state == "AWAITING_HUMAN" and (o.get("approval") or {}).get("kinds"):
            ap = o["approval"]
            out.append(("raise", f"approval:{pid}:{tid}:{ap.get('revision') or ''}", "approval",
                        "critical", f"{tid}: human {', '.join(ap['kinds'])} approval needed",
                        f"revision {str(ap.get('revision') or '')[:12]} — stage "
                        f"{ap.get('stage') or '?'}", ref))
        if human and state == "BLOCKED":
            bc = _s(o.get("blocker_class"), 40)
            if bc in ENV_BLOCKER_CLASSES:
                # an environment fault (Rojo down, MCP failed ...) is not a product
                # defect: a typed readiness warning, same dedupe prefix
                failing = [r for r in (o.get("readiness") or []) if isinstance(r, dict)
                           and r.get("ok") is not True and r.get("blocking", True)]
                out.append(("raise", f"blocked:{pid}:{tid}:{_hash(o.get('blocker'))}", "readiness",
                            "warning", f"{tid} waits on its {bc} ({len(failing) or '?'} readiness "
                                       f"check(s) failing)",
                            _s(o.get("blocker"), 600) or ", ".join(
                                _s(r.get("name"), 80) for r in failing[:6]), ref))
            else:
                out.append(("raise", f"blocked:{pid}:{tid}:{_hash(o.get('blocker'))}", "blocker",
                            "high", f"{tid} is BLOCKED", _s(o.get("blocker"), 600), ref))
        open_dec = {}
        for dcn in (o.get("decisions") or []):
            if isinstance(dcn, dict) and dcn.get("status") == "open" and dcn.get("decision_id") \
                    and dcn.get("asks") != "lead":
                open_dec[_s(dcn["decision_id"], 120)] = dcn
        for did, dcn in open_dec.items():
            out.append(("raise", f"decision:{pid}:{tid}:{did}", "decision", "high",
                        f"{tid}: decision needed ({_s(dcn.get('kind'), 40) or 'decision'})",
                        _s(dcn.get("question"), 600), ref))
        if o.get("decisions") is not None:
            for a in self._rows(c, f"SELECT dedupe_key FROM cc_alerts WHERE {_KEY_STARTS} AND "
                                   "status IN ('new','acknowledged')", (f"decision:{pid}:{tid}:",)):
                if a["dedupe_key"].split(":", 3)[3] not in open_dec:
                    out.append(("resolve", a["dedupe_key"], "decision no longer open "
                                "(answered, superseded or withdrawn)", "answered"))
        if "lead" in o:
            # a recovery case that needs Victor: one alert per case, resolved when
            # the case leaves NEEDS_VICTOR (or the task no longer has it)
            lead = o.get("lead") if isinstance(o.get("lead"), dict) else {}
            cid = _s(lead.get("case_id"), 120)
            needs = cid if lead.get("state") == "NEEDS_VICTOR" and cid else ""
            if needs:
                out.append(("raise", f"lead_needs_victor:{pid}:{tid}:{needs}", "lead_needs_victor",
                            "high", f"{tid}: lead recovery needs Victor",
                            " · ".join(x for x in (_s(lead.get("classification"), 40),
                                                   _s(lead.get("trigger"), 300),
                                                   _s(lead.get("outcome"), 300)) if x)
                            or f"case {needs}", ref))
            for a in self._rows(c, f"SELECT dedupe_key FROM cc_alerts WHERE {_KEY_STARTS} AND "
                                   "status IN ('new','acknowledged')",
                                (f"lead_needs_victor:{pid}:{tid}:",)):
                old_case = a["dedupe_key"].split(":", 3)[3]
                if old_case != needs:
                    out.append(("resolve", a["dedupe_key"],
                                f"recovery case is now {_s(lead.get('state'), 30) or 'gone'}"
                                if old_case == cid else "the task's recovery case changed",
                                "resolved"))
        if state == "FAILED":
            out.append(("raise", f"failed:{pid}:{tid}:{o.get('attempt')}", "failure", "high",
                        f"{tid} FAILED", _s(o.get("blocker") or o.get("reason") or o.get("next_action"), 600), ref))
        if state == "COMPLETE" and prev != "COMPLETE":
            out.append(("raise", f"complete:{pid}:{tid}", "completion", "info",
                        f"{tid} COMPLETE (coordinator verdict)", _s(o.get("published"), 300), ref))
        if state == "PAUSED" and o.get("pause_until") and \
                "usage alarm" not in str(o.get("pause_reason") or ""):   # (it has its own alert)
            out.append(("raise", f"budget_wait:{pid}:{tid}:{int(_f(o.get('pause_until')) or 0)}",
                        "budget_wait", "info", f"{tid} paused until a reset",
                        _s(o.get("pause_reason"), 400), ref))
        prefix = {"BLOCKED": "blocked", "FAILED": "failed", "AWAITING_HUMAN": "approval",
                  "PAUSED": "budget_wait"}.get(prev)
        if prev != state and prefix:
            for a in self._rows(c, f"SELECT dedupe_key FROM cc_alerts WHERE {_KEY_STARTS} "
                                   "AND status IN ('new','acknowledged')",
                                (f"{prefix}:{pid}:{tid}:",)):
                out.append(("resolve", a["dedupe_key"], f"task moved from {prev} to {state}",
                            "resolved"))
        if o.get("queue_exhausted"):
            out.append(("raise", f"queue_exhausted:{pid}:{o.get('queue_exhausted')}",
                        "queue_exhausted", "info", f"{pid}: approved queue has nothing left to run",
                        "every approved task is complete or cancelled", {"project_id": pid}))
        return out

    def _in_transition(self, c, o, st, now, src):
        pid, tid = _s(o.get("project_id"), 120), _s(o.get("task_id"), 120)
        sid_ = int(o.get("src_id") or 0)
        if not pid or not tid or not sid_:
            raise ValueError("transition ids")
        cur = c.execute("INSERT OR IGNORE INTO cc_transitions (project_id, task_id, src_id, ts, "
                        "from_state, to_state, actor, session_id, data) VALUES (?,?,?,?,?,?,?,?,?)",
                        (pid, tid, sid_, _f(o.get("ts")), _s(o.get("from"), 30), _s(o.get("to"), 30),
                         _s(o.get("actor"), 80), _s(o.get("session_id"), 160),
                         _j(o.get("evidence") or {})))
        if cur.rowcount:
            self._feed(c, "transition", pid, o.get("session_id"), f"{pid}/{tid}/{sid_}")
        return []

    def _in_coord_event(self, c, o, st, now, src):
        eid = _s(o.get("event_id"), 80)
        kind = _s(o.get("kind"), 40)
        detail = o.get("detail") if isinstance(o.get("detail"), dict) else {}
        if _past_retention(st, now, _f(o.get("ts"))):
            # v0.181.282: a re-sent event already past retention is neither stored nor
            # alerted on (once pruned, INSERT OR IGNORE would have taken it as new)
            return []
        fresh = True
        if eid and kind:
            cur = c.execute("INSERT OR IGNORE INTO cc_coord_events (event_id, project_id, task_id, "
                            "kind, ts, detail, received_ts) VALUES (?,?,?,?,?,?,?)",
                            (eid, _s(o.get("project_id"), 120), _s(o.get("task_id"), 120), kind,
                             _f(o.get("ts")) or now, _j(detail), now))
            # 2026-10-29: the coordinator re-sends recent events (every restart); an event
            # the router already has never raises its alert again (a cleared "Coordinator
            # error on GF-ENT1" from the day before kept popping back up)
            fresh = bool(cur.rowcount)
        if not fresh:
            return []
        cls = event_alert_class(kind, detail)
        if cls and eid:
            text = _s(detail.get("text") or detail.get("reason") or detail.get("error")
                      or detail.get("why"), 600)
            what = {"self_repair_exhausted": "self-repair exhausted",
                    "prep_failed": "a queued repo change did not land",
                    "pause_forgotten": "a pause or hold looks forgotten",
                    # the coordinator's own watch duties (selfheal and later rules): the
                    # event names what it is in detail.title
                    "watch": _s(detail.get("title"), 120) or "the coordinator needs a look"}[cls]
            return [("raise", f"{cls}:{eid}", cls, "high",
                     f"{o.get('task_id') or o.get('project_id') or 'coordinator'}: {what}",
                     text, {"project_id": o.get("project_id"), "task_id": o.get("task_id")})]
        if o.get("kind") == "error":
            return [("raise", f"coord_error:{_s(o.get('event_id'), 80)}", "coordinator_error",
                     "high", f"Coordinator error on {o.get('task_id') or o.get('project_id')}",
                     _s((o.get("detail") or {}).get("error"), 600),
                     {"project_id": o.get("project_id"), "task_id": o.get("task_id")})]
        return []

    def _in_lane_unit(self, c, o, st, now, src):
        uid = _s(o.get("unit_id"), 60)
        if not uid:
            raise ValueError("unit id")
        pid, tid = _s(o.get("project_id"), 120), _s(o.get("task_id"), 120)
        data = {k: v for k, v in o.items() if k not in ("type",)}
        prev = self._rows(c, "SELECT status, data, seq FROM cc_lane_units WHERE unit_id=?", (uid,))
        same = bool(prev) and prev[0]["status"] == _s(o.get("status"), 20) and \
            prev[0]["data"] == _j(data)
        seq = prev[0]["seq"] if same else self._feed(c, "lane_unit", pid, o.get("session_id") or "",
                                                     uid)
        c.execute("INSERT INTO cc_lane_units (unit_id, project_id, task_id, lane, status, session_id, "
                  "parent_session, parent_unit, artifact_id, data, updated_ts, received_ts, seq) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(unit_id) DO UPDATE SET "
                  "status=excluded.status, session_id=excluded.session_id, data=excluded.data, "
                  "parent_session=excluded.parent_session, updated_ts=excluded.updated_ts, "
                  "received_ts=excluded.received_ts, seq=excluded.seq",
                  (uid, pid, tid, _s(o.get("lane"), 40), _s(o.get("status"), 20),
                   _s(o.get("session_id"), 160), _s(o.get("parent_session"), 160),
                   _s(o.get("parent_unit"), 60), _s(o.get("artifact_id"), 80), _j(data),
                   _f(o.get("updated_ts")), now, seq))
        ref = {"project_id": pid, "task_id": tid, "session_id": o.get("session_id") or ""}
        viol = ((o.get("envelope") or {}).get("checks") or {}).get("violations")
        if viol:
            return [("raise", f"helper_violation:{uid}", "helper_violation", "high",
                     f"{tid}: helper {uid} tried a tool it may not use",
                     ", ".join(_s(v.get("tool"), 60) for v in viol[:5] if isinstance(v, dict))
                     + " — the session's permissions deny these; check the helper agent "
                       "definition", ref)]
        return []

    def _in_artifact(self, c, o, st, now, src):
        aid = _s(o.get("artifact_id"), 80)
        if not aid:
            raise ValueError("artifact id")
        thumb = o.get("thumbnail_b64")
        if not isinstance(thumb, str) or len(thumb) > MAX_THUMB_B64:
            thumb = None
        data = {k: v for k, v in o.items() if k not in ("type", "thumbnail_b64")}
        data["thumbnail"] = bool(thumb)
        prev = self._rows(c, "SELECT status, data, seq, thumb IS NOT NULL AS has FROM cc_artifacts "
                             "WHERE artifact_id=?", (aid,))
        if prev and not thumb and prev[0]["has"]:
            data["thumbnail"] = True                       # the stored thumbnail is kept
        same = bool(prev) and prev[0]["status"] == _s(o.get("status"), 20) and \
            prev[0]["data"] == _j(data) and not (thumb and not prev[0]["has"])
        seq = prev[0]["seq"] if same else self._feed(c, "artifact", o.get("project_id"), "", aid)
        c.execute("INSERT INTO cc_artifacts (artifact_id, project_id, task_id, rel_path, generation, "
                  "sha256, status, data, thumb, mime, received_ts, seq) VALUES (?,?,?,?,?,?,?,?,?,?,?,?) "
                  "ON CONFLICT(artifact_id) DO UPDATE SET status=excluded.status, data=excluded.data, "
                  "thumb=COALESCE(excluded.thumb, cc_artifacts.thumb), received_ts=excluded.received_ts, "
                  "seq=excluded.seq",
                  (aid, _s(o.get("project_id"), 120), _s(o.get("task_id"), 120),
                   _s(o.get("rel_path"), 300), int(o.get("generation") or 0),
                   _s(o.get("sha256"), 64), _s(o.get("status"), 20), _j(data), thumb,
                   _s(o.get("mime"), 40), now, seq))
        return []

    _BUILD_THUMB = re.compile(r"^thumbs/\d{2}\.(png|jpg)$")
    BUILD_THUMBS_MAX = 24
    BUILD_LOG_CAP = 40000
    BUILD_DIFF_CAP = 60000

    def _in_build_run(self, c, o, st, now, src):
        """One Blender run's journal entry (build replay, v0.168.0). Thumbnails come only on
        the first send; a later send without them keeps the stored ones."""
        rid = _s(o.get("run_id"), 200)
        if not rid or len(rid) > 120:
            raise ValueError("run id")
        entry = o.get("entry")
        entry = dict(entry) if isinstance(entry, dict) else {}
        if isinstance(entry.get("log_tail"), str):
            entry["log_tail"] = entry["log_tail"][-self.BUILD_LOG_CAP:]
        if isinstance(entry.get("script"), dict):
            sc = dict(entry["script"])
            if isinstance(sc.get("diff"), str):
                sc["diff"] = sc["diff"][:self.BUILD_DIFF_CAP]
            entry["script"] = sc
        thumbs = {}
        raw = o.get("thumbs")
        for t in (raw if isinstance(raw, list) else [])[:self.BUILD_THUMBS_MAX]:
            if not isinstance(t, dict):
                continue
            name, mime, b64 = t.get("name"), t.get("mime"), t.get("b64")
            if not (isinstance(name, str) and self._BUILD_THUMB.match(name)):
                continue
            if mime not in ("image/png", "image/jpeg"):
                continue
            if not isinstance(b64, str) or not b64 or len(b64) > MAX_THUMB_B64:
                continue
            thumbs[name] = {"mime": mime, "b64": b64}
        pid, tid = _s(o.get("project_id"), 120), _s(o.get("task_id"), 120)
        data = _j(entry)
        prev = self._rows(c, "SELECT data, seq, thumbs FROM cc_build_runs WHERE run_id=?", (rid,))
        same = bool(prev) and prev[0]["data"] == data and not (thumbs and not prev[0]["thumbs"])
        seq = prev[0]["seq"] if same else self._feed(c, "build_run", pid, "", rid)
        c.execute("INSERT INTO cc_build_runs (run_id, project_id, task_id, ts, data, thumbs, "
                  "received_ts, seq) VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(run_id) DO UPDATE SET "
                  "project_id=excluded.project_id, task_id=excluded.task_id, ts=excluded.ts, "
                  "data=excluded.data, thumbs=COALESCE(excluded.thumbs, cc_build_runs.thumbs), "
                  "received_ts=excluded.received_ts, seq=excluded.seq",
                  (rid, pid, tid, _f(o.get("ts")) or _f(entry.get("started_ts")) or now, data,
                   _j(thumbs) if thumbs else None, now, seq))
        return []

    def build_runs(self, project: str, task: str, projects: list) -> dict:
        """A task's Blender runs, oldest first: each journal entry plus its thumbnail names."""
        if projects and project not in projects:
            raise ControlError("unknown task", "not_found", 404)
        runs = []
        for r in self.db.query("SELECT run_id, ts, data, thumbs FROM cc_build_runs WHERE "
                               "project_id=? AND task_id=? ORDER BY ts, run_id", (project, task)):
            e = _uj(r["data"], {}) or {}
            e["run_id"] = r["run_id"]
            e.setdefault("started_ts", r["ts"])
            e["thumbs"] = sorted((_uj(r["thumbs"], {}) or {}).keys())
            runs.append(e)
        return {"project_id": project, "task_id": task, "runs": runs, "server_ts": self.clock()}

    def build_thumb(self, run_id: str, name: str, projects: list) -> tuple:
        r = self.db.query_one("SELECT project_id, thumbs FROM cc_build_runs WHERE run_id=?",
                              (run_id,))
        if not r or (projects and r["project_id"] not in projects):
            raise ControlError("unknown build run", "not_found", 404)
        t = (_uj(r["thumbs"], {}) or {}).get(name)
        if not isinstance(t, dict):
            raise ControlError("no such thumbnail", "no_thumbnail", 404)
        import base64
        import binascii
        try:
            raw = base64.b64decode("".join(str(t.get("b64") or "").split()), validate=True)
        except (binascii.Error, ValueError, TypeError):
            raw = b""
        if not raw:
            raise ControlError("thumbnail unreadable", "no_thumbnail", 404)
        mime = t.get("mime")
        if mime not in ("image/png", "image/jpeg"):
            mime = "application/octet-stream"
        return raw, mime

    def _in_lane_state(self, c, o, st, now, src):
        pid = _s(o.get("project_id"), 120)
        if not pid:
            raise ValueError("project")
        data = _j({k: o.get(k) for k in ("enabled", "lanes", "settings") if o.get(k) is not None})
        paused = 1 if o.get("paused") else 0
        prev = self._rows(c, "SELECT paused, data FROM cc_lane_state WHERE project_id=?", (pid,))
        c.execute("INSERT INTO cc_lane_state (project_id, paused, data, received_ts) VALUES (?,?,?,?) "
                  "ON CONFLICT(project_id) DO UPDATE SET paused=excluded.paused, data=excluded.data, "
                  "received_ts=excluded.received_ts", (pid, paused, data, now))
        if not (prev and prev[0]["paused"] == paused and prev[0]["data"] == data):
            self._feed(c, "lane_state", pid, "", pid)
        return []

    def _in_project(self, c, o, st, now, src):
        pid = _s(o.get("project_id"), 120)
        stt = project_status(o)
        if not pid or stt is None:
            raise ValueError("project status")
        self._put_project_status(c, pid, stt, src, _f(o.get("ts") or o.get("observed_ts")), now)
        return []


    # the coordinator bridge's observation type for the same status
    _in_project_pause = _in_project

    def _put_project_status(self, c, pid: str, stt: dict, src: str, source_ts, now) -> None:
        """Store one project's pause status; a feed row only when it changed."""
        data = _j(stt)
        prev = self._rows(c, "SELECT data FROM cc_project_status WHERE project_id=?", (pid,))
        changed = not (prev and prev[0]["data"] == data)
        seq = self._feed(c, "project_status", pid, "", pid) if changed else None
        c.execute("INSERT INTO cc_project_status (project_id, data, source_id, source_ts, "
                  "received_ts, seq) VALUES (?,?,?,?,?,?) ON CONFLICT(project_id) DO UPDATE SET "
                  "data=excluded.data, source_id=excluded.source_id, source_ts=excluded.source_ts, "
                  "received_ts=excluded.received_ts, "
                  "seq=COALESCE(excluded.seq, cc_project_status.seq)",
                  (pid, data, _s(src, 120), source_ts, now, seq))

    @staticmethod
    def _project_status_out(r: dict) -> dict:
        return {**(_uj(r.get("data"), {}) or {}), "project_id": r["project_id"],
                "source_id": r.get("source_id") or "", "received_ts": r.get("received_ts"),
                "source_ts": r.get("source_ts")}

    def project_statuses(self, projects: list) -> dict:
        """{pid: status} for the projects this operator may see."""
        pf, pa = self._pfilter(projects)
        return {r["project_id"]: self._project_status_out(r) for r in self.db.query(
            f"SELECT * FROM cc_project_status WHERE 1=1{pf}", pa)}

    # ------------------------------------------------------------------ lanes (reads)

    def lanes(self, projects: list, project: str, task: str = "") -> dict:
        if projects and project not in projects:
            raise ControlError("unknown project", "not_found", 404)
        where, args = "project_id=?", [project]
        if task:
            where += " AND task_id=?"
            args.append(task)
        units = []
        for r in self.db.query(f"SELECT * FROM cc_lane_units WHERE {where} ORDER BY "
                               f"COALESCE(json_extract(data,'$.created_ts'),0)", args):
            d = _uj(r["data"], {})
            units.append({**d, "unit_id": r["unit_id"], "status": r["status"], "seq": r["seq"],
                          "received_ts": r["received_ts"]})
        arts = []
        for r in self.db.query(f"SELECT artifact_id, project_id, task_id, rel_path, generation, sha256, "
                               f"status, data, mime, received_ts, thumb IS NOT NULL AS has_thumb "
                               f"FROM cc_artifacts WHERE {where} ORDER BY rel_path, generation", args):
            arts.append({**_uj(r.pop("data"), {}), **r})
        state = self.db.query_one("SELECT * FROM cc_lane_state WHERE project_id=?", (project,))
        if state:
            state = {"paused": bool(state["paused"]), **_uj(state["data"], {}),
                     "received_ts": state["received_ts"]}
        return {"units": units, "artifacts": arts, "state": state, "server_ts": self.clock()}

    def artifact_thumb(self, artifact_id: str, projects: list) -> tuple:
        r = self.db.query_one("SELECT project_id, thumb, mime FROM cc_artifacts WHERE artifact_id=?",
                              (artifact_id,))
        if not r or (projects and r["project_id"] not in projects):
            raise ControlError("unknown artifact", "not_found", 404)
        if not r["thumb"]:
            raise ControlError("no thumbnail (image over the bridge's thumbnail size limit)",
                               "no_thumbnail", 404)
        import base64
        import binascii
        try:
            raw = base64.b64decode("".join(str(r["thumb"]).split()), validate=True)
        except (binascii.Error, ValueError, TypeError):
            raw = b""
        if not raw:
            raise ControlError("thumbnail unreadable", "no_thumbnail", 404)
        return raw, (r["mime"] if r["mime"] in ("image/png", "image/jpeg", "image/webp", "image/gif")
                     else "application/octet-stream")

    # ------------------------------------------------------------------ alerts

    def raise_alert(self, key: str, kind: str, severity: str, title: str, detail: str,
                    ref: dict) -> Optional[dict]:
        """ref: project_id, task_id, session_id, request_id it is about, and `facts`: the figures
        and names an e-mail about it may hold (alert_ways.FACTS)."""
        now = self.clock()
        reopened = False
        from .alert_ways import clean_facts
        facts = _j(clean_facts(ref.get("facts"))) if isinstance(ref.get("facts"), dict) else None
        with self._tx() as c:
            row = self._rows(c, "SELECT * FROM cc_alerts WHERE dedupe_key=?", (key,))
            if row and row[0]["status"] in ("new", "acknowledged"):
                return row[0]                       # same event: no new alert, no repeat sound
            if row and (row[0]["status"] == "dismissed" or (
                    row[0]["status"] == "resolved" and row[0]["kind"] in STICKY_RESOLVED_KINDS)):
                # the operator dismissed this occurrence (or the record was
                # cleared): it stays out of the bell until its condition clears
                return row[0]
            if row:
                # it was resolved and happened again (a new occurrence)
                aid = row[0]["alert_id"]
                seq = self._feed(c, "alert", ref.get("project_id"), ref.get("session_id"), aid)
                prev = row[0]
                rank = {s: i for i, s in enumerate(SEVERITIES)}
                quiet = (prev["status"] == "resolved" and prev.get("ack_ts")
                         and now - float(prev.get("resolved_ts") or 0) < REOPEN_QUIET_SECONDS
                         and rank.get(severity, 0) <= rank.get(prev["severity"], 0))
                if quiet:
                    # the same problem the operator already acknowledged came back
                    # soon after clearing: reopen it still acknowledged (visible,
                    # no new "new" badge or sound); a worse severity is new again
                    c.execute("UPDATE cc_alerts SET status='acknowledged', title=?, detail=?, "
                              "updated_ts=?, resolved_ts=NULL, resolution=NULL, seq=? WHERE "
                              "alert_id=?", (_cut(title, 300), _cut(detail, 2000), now, seq, aid))
                    c.execute("INSERT INTO cc_alert_log (alert_id, ts, event, actor, detail) "
                              "VALUES (?,?,?,?,?)", (aid, now, "reopened", "foundry",
                                                     f"{key} (still acknowledged by "
                                                     f"{prev.get('ack_by') or 'operator'})"))
                    reopened = True
                if not reopened:
                    c.execute("UPDATE cc_alerts SET status='new', severity=?, title=?, detail=?, "
                              "updated_ts=?, ack_by=NULL, ack_ts=NULL, resolved_ts=NULL, "
                              "resolution=NULL, seq=?, facts=? WHERE alert_id=?",
                              (severity, _cut(title, 300), _cut(detail, 2000), now, seq, facts, aid))
            else:
                aid = f"al-{uuid.uuid4().hex[:16]}"
                seq = self._feed(c, "alert", ref.get("project_id"), ref.get("session_id"), aid)
                c.execute("INSERT INTO cc_alerts (alert_id, dedupe_key, kind, severity, project_id, "
                          "task_id, session_id, request_id, title, detail, status, created_ts, "
                          "updated_ts, seq, facts) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          (aid, key, kind, severity if severity in SEVERITIES else "warning",
                           _s(ref.get("project_id"), 120), _s(ref.get("task_id"), 120),
                           _s(ref.get("session_id"), 160), _s(ref.get("request_id"), 160),
                           _cut(title, 300), _cut(detail, 2000), "new", now, now, seq, facts))
            if not reopened:
                c.execute("INSERT INTO cc_alert_log (alert_id, ts, event, actor, detail) VALUES "
                          "(?,?,?,?,?)", (aid, now, "raised", "foundry", key))
        self._notify()
        return self.alert(aid)

    def _resolve(self, key: str, why: str, status: str = "resolved") -> None:
        now = self.clock()
        with self._tx() as c:
            row = self._rows(c, "SELECT alert_id, status, project_id, session_id FROM cc_alerts "
                                "WHERE dedupe_key=?", (key,))
            # a dismissed alert resolves too, so a later occurrence alerts again
            if not row or row[0]["status"] not in ("new", "acknowledged", "dismissed"):
                return
            aid = row[0]["alert_id"]
            seq = self._feed(c, "alert", row[0]["project_id"], row[0]["session_id"], aid)
            c.execute("UPDATE cc_alerts SET status=?, resolved_ts=?, resolution=?, updated_ts=?, "
                      "seq=? WHERE alert_id=?", (status, now, why[:300], now, seq, aid))
            c.execute("INSERT INTO cc_alert_log (alert_id, ts, event, actor, detail) VALUES "
                      "(?,?,?,?,?)", (aid, now, status, "foundry", why[:300]))
        self._notify()

    def alert(self, alert_id: str) -> Optional[dict]:
        return self.db.query_one("SELECT * FROM cc_alerts WHERE alert_id=?", (alert_id,))

    def alerts(self, projects: list, status: str = "", limit: int = 100,
               include_log: bool = False, own_only: bool = False) -> list[dict]:
        """own_only (a user's session, v0.181.317): no router-wide alerts (no project)."""
        where, args = [], []
        if status == "open":
            where.append("status IN ('new','acknowledged')")
        elif status:
            where.append("status=?")
            args.append(status)
        if projects:
            ph = ",".join("?" * len(projects))
            where.append(f"project_id IN ({ph})" if own_only
                         else f"(project_id='' OR project_id IN ({ph}))")
            args += projects
            where.append(f"kind NOT IN ({','.join('?' * len(OWNER_ALERTS))})")
            args += OWNER_ALERTS
        rows = self.db.query("SELECT * FROM cc_alerts" + (" WHERE " + " AND ".join(where)
                                                          if where else "")
                             + " ORDER BY updated_ts DESC LIMIT ?", (*args, max(1, min(500, limit))))
        if include_log:
            for r in rows:
                r["log"] = self.db.query("SELECT ts, event, actor, detail FROM cc_alert_log WHERE "
                                         "alert_id=? ORDER BY id DESC LIMIT 30", (r["alert_id"],))
        return rows

    def acknowledge(self, alert_id: str, actor: str, projects: list,
                    own_only: bool = False) -> dict:
        """Read/acknowledged: nothing else. It answers no question, grants no
        permission and resolves no blocker."""
        a = self.alert(alert_id)
        if not a or (projects and (a["kind"] in OWNER_ALERTS or
                                   a["project_id"] and a["project_id"] not in projects)) \
                or (own_only and not a["project_id"]):
            raise ControlError("no such alert", "not_found", 404)
        now = self.clock()
        with self._tx() as c:
            if a["status"] == "new":
                seq = self._feed(c, "alert", a["project_id"], a["session_id"], alert_id)
                c.execute("UPDATE cc_alerts SET status='acknowledged', ack_by=?, ack_ts=?, "
                          "updated_ts=?, seq=? WHERE alert_id=?", (actor, now, now, seq, alert_id))
            c.execute("INSERT INTO cc_alert_log (alert_id, ts, event, actor, detail) VALUES "
                      "(?,?,?,?,?)", (alert_id, now, "acknowledged", actor, ""))
        self._notify()
        if a["kind"] in INFO_RECORD_KINDS and self.settings().get("alert_autoclear", True):
            # an info record has nothing left to wait on once it is read
            self._resolve(a["dedupe_key"], "auto-cleared: info record acknowledged")
        return self.alert(alert_id)

    def dismiss(self, alert_id: str, actor: str, projects: list, own_only: bool = False) -> dict:
        """Hide an alert from the bell and the open list. It stays stored (filter
        "dismissed") with who dismissed it; nothing is answered or resolved."""
        a = self.alert(alert_id)
        if not a or (projects and (a["kind"] in OWNER_ALERTS or
                                   a["project_id"] and a["project_id"] not in projects)) \
                or (own_only and not a["project_id"]):
            raise ControlError("no such alert", "not_found", 404)
        if a["status"] in OPEN_ALERT:
            self._dismiss_rows([a], actor)
        return self.alert(alert_id)

    def dismiss_info(self, actor: str, projects: list, own_only: bool = False) -> dict:
        """Bulk: dismiss every open info-severity alert the operator can see."""
        rows = [a for a in self.alerts(projects, "open", 500, own_only=own_only)
                if a["severity"] == "info"]
        self._dismiss_rows(rows, actor)
        return {"dismissed": len(rows), "alert_ids": [a["alert_id"] for a in rows]}

    def _dismiss_rows(self, rows: list, actor: str) -> None:
        if not rows:
            return
        now = self.clock()
        with self._tx() as c:
            for a in rows:
                seq = self._feed(c, "alert", a["project_id"], a["session_id"], a["alert_id"])
                c.execute("UPDATE cc_alerts SET status='dismissed', resolved_ts=?, resolution=?, "
                          "updated_ts=?, seq=? WHERE alert_id=? AND status IN "
                          "('new','acknowledged')",
                          (now, f"dismissed by {actor}"[:300], now, seq, a["alert_id"]))
                c.execute("INSERT INTO cc_alert_log (alert_id, ts, event, actor, detail) VALUES "
                          "(?,?,?,?,?)", (a["alert_id"], now, "dismissed", actor, ""))
        self._notify()

    def autoclear_alerts(self) -> list[str]:
        """Resolve open alerts whose condition is gone (status resolved with an
        "auto-cleared: ..." reason; never deleted). Run by the watchdog sweep:
          pause_forgotten   the task is no longer PAUSED
          completion /      acknowledged, or older than alert_info_hours
            queue_exhausted
          any task alert    the task is COMPLETE or CANCELLED (completion
                            records excepted: they age out instead)
          coordinator_error no new error on that task for alert_error_quiet_hours
        Returns the dedupe keys it resolved."""
        st = self.settings()
        if not st.get("alert_autoclear", True):
            return []
        now = self.clock()
        rows = self.db.query("SELECT * FROM cc_alerts WHERE status IN ('new','acknowledged')")
        if not rows:
            return []
        # every task's state: read on the second connection (it held the lock 1.0-1.7 s)
        read = getattr(self.db, "ro_query", None) or self.db.query
        states = {(r["project_id"], r["task_id"]): r["state"]
                  for r in read("SELECT project_id, task_id, state FROM cc_tasks")}
        info_s = float(st["alert_info_hours"]) * 3600
        quiet_s = float(st["alert_error_quiet_hours"]) * 3600
        last_err: dict = {}
        for r in self.db.query("SELECT project_id, task_id, MAX(updated_ts) AS t FROM cc_alerts "
                               "WHERE kind='coordinator_error' GROUP BY project_id, task_id"):
            last_err[(r["project_id"] or "", r["task_id"] or "")] = float(r["t"] or 0)
        out = []
        for a in rows:
            kind, tid = a["kind"], a["task_id"] or ""
            key = (a["project_id"] or "", tid)
            tstate = states.get(key) if tid else None
            why = ""
            if kind == "pause_forgotten":
                if tstate and tstate != "PAUSED":
                    why = f"{tid} is {tstate} now (no longer paused)"
            elif kind in INFO_RECORD_KINDS:
                if a["status"] == "acknowledged":
                    why = "info record acknowledged"
                elif now - float(a["updated_ts"] or 0) >= info_s:
                    why = f"info record older than {st['alert_info_hours']} h"
            if not why and kind != "completion" and tstate in ("COMPLETE", "CANCELLED"):
                why = f"{tid} is {tstate}"
            if not why and kind == "coordinator_error":
                if now - last_err.get(key, float(a["updated_ts"] or 0)) >= quiet_s:
                    why = (f"no new coordinator error on {tid or a['project_id'] or 'it'} for "
                           f"{st['alert_error_quiet_hours']} h")
            if why:
                self._resolve(a["dedupe_key"], f"auto-cleared: {why}")
                out.append(a["dedupe_key"])
        return out

    def delivery(self, alert_id: str, actor: str, channel: str, result: str, detail: str = "") -> None:
        if channel not in ("visual", "audio", "notification", "test"):
            raise ControlError("channel must be visual|audio|notification|test")
        if alert_id != "test" and not self.alert(alert_id):
            raise ControlError("no such alert", "not_found", 404)
        self.db.execute("INSERT INTO cc_alert_log (alert_id, ts, event, actor, detail) VALUES "
                        "(?,?,?,?,?)", (alert_id, self.clock(), f"{channel}:{_s(result, 30)}",
                                        actor, _s(detail, 300)))

    # ------------------------------------------------------------------ watchdog

    def watchdog(self) -> list[str]:
        """Source heartbeat expiry, checked by Foundry on its own timer. A
        coordinator that crashed cannot report its own crash; this does."""
        st = self.settings()
        now = self.clock()
        out = []
        for s in self.db.query("SELECT * FROM cc_sources"):
            limit = st["coordinator_expiry_s"] if s["kind"] == "coordinator" else st["bridge_expiry_s"]
            age = now - (s["last_seen"] or 0)
            key = f"stale:{s['source_id']}"
            if age > limit:
                what = ("coordinator heartbeat expired (the engine loop stopped, crashed, lost "
                        "the network, or the workstation is asleep)" if s["kind"] == "coordinator"
                        else "Foundry Client heartbeat expired (client closed, network down or "
                             "workstation asleep): stack actions cannot be delivered"
                        if s["kind"] == "client"
                        else "workstation telemetry bridge heartbeat expired (bridge stopped, "
                             "network down or workstation asleep): live views are stale")
                det = _uj(s.get("detail"), {}) or {}
                if det.get("user_key"):
                    # a user's machine asleep is theirs to see, never a router-wide alarm
                    prj = [str(x) for x in (det.get("projects") or []) if x]
                    if not prj:
                        continue
                    self.raise_alert(key, "source_stale", "warning",
                                     f"{s['kind']} {s['source_id']} silent for {int(age)}s",
                                     what, {"project_id": prj[0]})
                else:
                    self.raise_alert(key, "source_stale", "high",
                                     f"{s['kind']} {s['source_id']} silent for {int(age)}s",
                                     what, {})
                out.append(key)
        # unclaimed actions past their expiry: never delivered, safe to expire
        for a in self.db.query("SELECT action_id FROM cc_actions WHERE (status='accepted' OR "
                               "(status='queued' AND kind IN ('answer_question','reply_permission'))"
                               ") AND expires_ts < ?", (now,)):
            self._set_action(a["action_id"], "expired", "foundry",
                             "not claimed by the coordinator before it expired; nothing was sent")
        # claimed by a source that has been gone longer than the action was to live: only that
        # source would be offered it again, so without this it blocks the next one for ever
        for a in self.db.query("SELECT a.action_id, a.claimed_by FROM cc_actions a LEFT JOIN "
                               "cc_sources s ON s.source_id=a.claimed_by WHERE a.status='claimed' "
                               "AND a.expires_ts < ? AND COALESCE(s.last_seen, a.claimed_ts, 0) < "
                               "? - (a.expires_ts - a.created_ts)", (now, now)):
            self._set_action(a["action_id"], "expired", "foundry",
                             f"{a['claimed_by']} took it and has not been seen since; whether it "
                             "was carried out is not known")
        # alerts whose condition is gone resolve themselves (not part of `out`:
        # that lists the stale sources this pass raised)
        try:
            self.autoclear_alerts()
        except Exception:                                        # noqa: BLE001
            log.exception("alert auto-clear failed")
        return out

    def sources(self, projects: Optional[list] = None) -> list[dict]:
        """Every heart-beating source. A project-restricted operator sees only
        sources that declared at least one of its projects (hosts and project
        lists of other projects stay hidden)."""
        st = self.settings()
        now = self.clock()
        out = []
        for s in self.db.query("SELECT * FROM cc_sources ORDER BY kind, source_id"):
            limit = st["coordinator_expiry_s"] if s["kind"] == "coordinator" else st["bridge_expiry_s"]
            s["detail"] = _uj(s["detail"], {})
            if projects and not set(s["detail"].get("projects") or []) & set(projects):
                continue
            s["capabilities"] = _uj(s["capabilities"], {})
            s["age_s"] = round(now - (s["last_seen"] or 0), 1)
            s["fresh"] = s["age_s"] <= limit
            s["expiry_s"] = limit
            out.append(s)
        return out

    # per-project blocks of a coordinator heartbeat, cut to the session's projects
    _PER_PROJECT = ("board", "tracks", "orders", "prep_queue", "event_stream", "studio_edits",
                    "games", "quality", "grades", "examples", "software")
    # what a session limited to projects sees of a source besides those (v0.181.317)
    _SAFE_DETAIL = ("contract", "coordinator_version", "foundry_version", "client_version",
                    "manager_version", "features", "overall", "tick", "uptime_s",
                    "capture_boundary", "store_schema", "compat")

    def public_sources(self, projects: Optional[list] = None) -> list[dict]:
        """sources() as the pages get them. A session limited to projects gets each
        source's per-project blocks cut to its projects and a few plain fields; never
        another project's board, tracks, orders, checks, the watch log, the slot pool,
        Kilo's numbers, components or services (v0.181.317)."""
        out = self.sources(projects)
        if not projects:
            return out
        return [self._trim_source(s, projects) for s in out]

    def _trim_source(self, s: dict, projects: list) -> dict:
        d = s.get("detail") if isinstance(s.get("detail"), dict) else _uj(s.get("detail"), {})
        keep = {k: d[k] for k in self._SAFE_DETAIL if k in (d or {})}
        for k in self._PER_PROJECT:
            v = (d or {}).get(k)
            if isinstance(v, dict):
                keep[k] = {p: x for p, x in v.items() if p in projects}
        keep["projects"] = [p for p in ((d or {}).get("projects") or []) if p in projects]
        if isinstance((d or {}).get("checks"), list):
            keep["checks"] = [c for c in d["checks"]
                              if isinstance(c, dict) and c.get("project") in projects]
        out = {**s, "detail": keep}
        caps = s.get("capabilities")
        if isinstance(caps, dict) and s.get("kind") == "bridge":
            # a bridge reports its capabilities per project it watches
            out["capabilities"] = {p: v for p, v in caps.items() if p in projects}
        return out

    # ------------------------------------------------------------------ reads

    @staticmethod
    def _pfilter(projects: list, col: str = "project_id") -> tuple[str, tuple]:
        if not projects:
            return "", ()
        return f" AND {col} IN ({','.join('?' * len(projects))})", tuple(projects)

    def _session_out(self, r: dict) -> dict:
        r = dict(r)
        r["data"] = _uj(r.get("data"), {})
        return r

    def overview(self, projects: list, hours: float = 168) -> dict:
        since = self.clock() - hours * 3600
        pf, pa = self._pfilter(projects)
        tasks = []
        for r in self.db.query(f"SELECT * FROM cc_tasks WHERE received_ts >= ?{pf} ORDER BY "
                               "received_ts DESC", (since, *pa)):
            r["data"] = _uj(r["data"], {})
            tasks.append(self._with_views(r))
        # Work-tab snapshots fill in tasks the bridge hasn't reported yet
        known = {(t["project_id"], t["task_id"]) for t in tasks}
        for r in self.db.query(f"SELECT * FROM work_tasks WHERE updated_ts >= ?{pf}", (since, *pa)):
            if (r["project_id"], r["task_id"]) not in known:
                d = _uj(r.get("data"), {})
                tasks.append({"project_id": r["project_id"], "task_id": r["task_id"],
                              "state": r["state"], "data": {**d, "source": "work snapshot"},
                              "received_ts": r["updated_ts"], "seq": 0})
        sessions = [self._session_out(r) for r in self.db.query(
            f"SELECT * FROM cc_sessions WHERE COALESCE(updated_ts, created_ts) >= ?{pf} "
            "ORDER BY created_ts", (since, *pa))]
        known_s = {s["session_id"] for s in sessions}
        for r in self.db.query(f"SELECT * FROM work_sessions WHERE updated_ts >= ?{pf}", (since, *pa)):
            if r["session_id"] not in known_s:
                sessions.append({"session_id": r["session_id"], "project_id": r["project_id"],
                                 "task_id": r["task_id"], "run_id": r["run_id"], "role": r["role"],
                                 "parent_id": r["parent_session_id"], "model": r["persona"],
                                 "status": "", "status_source": "work binding only (no Kilo "
                                 "observation yet)", "created_ts": r["created_ts"],
                                 "ended_ts": r["ended_ts"], "outcome": r["outcome"], "data": {},
                                 "binding_only": True})
        pend = self.db.query(f"SELECT * FROM cc_pending WHERE status='open'{pf} ORDER BY created_ts",
                             pa)
        for p in pend:
            p["data"] = _uj(p["data"], {})
        pstat = self.project_statuses(projects)
        return {"contract": CONTRACT, "server_ts": self.clock(), "seq": self.last_seq(),
                "tasks": tasks, "sessions": sessions, "pending": pend,
                "sources": self.public_sources(projects), "project_status": pstat, "projects": sorted(
                    {t["project_id"] for t in tasks} | {s["project_id"] for s in sessions if
                                                         s.get("project_id")} | set(pstat)),
                "settings": {k: self.settings()[k] for k in ("min_refresh_s",
                                                             "collect_reasoning",
                                                             "collect_tool_output",
                                                             "retention_days")}}

    def transitions(self, project: str, task: str, limit: int = 200) -> list[dict]:
        rows = self.db.query("SELECT * FROM cc_transitions WHERE project_id=? AND task_id=? "
                             "ORDER BY src_id DESC LIMIT ?", (project, task, max(1, min(1000, limit))))
        for r in rows:
            r["data"] = _uj(r["data"], {})
        return rows

    # States in which the recorded checks/review cannot belong to the run in
    # progress: a new implementation round is under way (or about to start).
    _PRE_VERIFY = ("QUEUED", "READY", "IMPLEMENTING", "CHANGES_REQUIRED")

    def _safe_view(self, task: dict) -> dict:
        try:
            return self.verification_view(task)
        except Exception as e:                                    # noqa: BLE001
            return {"error": f"verification view unavailable: {type(e).__name__}"}

    def verification_view(self, task: dict) -> dict:
        """What the Verification panel needs to be honest, derived from the
        bridge's task data plus recorded transitions and operator actions:
        which revision the checks and the review were for and when, whether
        those are from a previous run, whether the current head differs from
        the checked revision, and whether an operator authorized recovery after
        the attempt budget ran out. Observations only; it decides nothing."""
        d = task.get("data") or {}
        pid, tid, state = task.get("project_id"), task.get("task_id"), task.get("state") or ""
        eff = (d.get("resume_state") or state) if state == "PAUSED" else state
        previous = eff in self._PRE_VERIFY
        current = d.get("workspace_head") or d.get("head_sha") or None
        current_src = "workspace HEAD" if d.get("workspace_head") else "task head" if current else ""

        def differs(sha):
            return bool(sha and current and str(sha) != str(current))

        ver = [v for v in (d.get("verification") or []) if isinstance(v, dict)]
        checks = None
        if ver:
            # the newest executed row names the revision the set was run against
            newest = max(ver, key=lambda v: _f(v.get("executed_ts")) or 0)
            sha = newest.get("revision") or next(
                (v["revision"] for v in reversed(ver) if v.get("revision")), None)
            revs = list(dict.fromkeys(str(v["revision"]) for v in ver if v.get("revision")))
            checks = {"revision": sha, "revisions": revs,
                      "executed_ts": _f(newest.get("executed_ts")),
                      # recorded checks predate a VERIFYING run in progress too
                      "previous_run": previous or eff == "VERIFYING", "stale": differs(sha),
                      "verification_id": d.get("verification_id")}
        rv = next((r for r in reversed(d.get("reviews") or []) if isinstance(r, dict)), None)
        review = None
        if rv:
            review = {"verdict": rv.get("verdict"), "valid": rv.get("valid"),
                      "persona": rv.get("persona"), "reviewed_sha": rv.get("reviewed_sha"),
                      "ts": _f(rv.get("ts")),
                      "previous_run": previous or eff in ("VERIFYING", "REVIEWING"),
                      "stale": differs(rv.get("reviewed_sha"))}
        # --- attempt budget and operator recovery
        lim = d.get("limits") or {}
        used = int(d.get("attempt") or 0)
        mx = int(lim.get("max_attempts") or 0) or None
        rg = d.get("retry_guidance") if isinstance(d.get("retry_guidance"), dict) else {}
        extra = 1 if rg.get("status") == "repair" and rg.get("extra_attempts") == 1 else 0
        stops = self.db.query("SELECT MAX(ts) AS t FROM cc_transitions WHERE project_id=? AND "
                              "task_id=? AND to_state IN ('BLOCKED','FAILED')", (pid, tid))
        last_stop = (stops[0]["t"] if stops else None) or 0
        recovery = None
        acts = self.db.query("SELECT action_id, actor, status, payload, created_ts, updated_ts "
                             "FROM cc_actions WHERE project_id=? AND task_id=? AND kind='unblock' "
                             "AND status NOT IN ('rejected','failed','expired','cancelled') "
                             "ORDER BY created_ts DESC LIMIT 1", (pid, tid))
        if acts and (acts[0]["created_ts"] or 0) >= last_stop:
            a = acts[0]
            pl = _uj(a.get("payload"), {}) or {}
            recovery = {"kind": "unblock", "reset_attempts": bool(pl.get("reset_attempts")),
                        "by": a.get("actor"), "ts": a.get("created_ts"),
                        "status": a.get("status"), "action_id": a.get("action_id"),
                        "resolution": _s(pl.get("resolution"), 300)}
        if recovery is None:
            tr = self.db.query("SELECT ts, actor, from_state, data FROM cc_transitions WHERE "
                               "project_id=? AND task_id=? AND to_state='READY' AND from_state IN "
                               "('BLOCKED','FAILED') ORDER BY src_id DESC LIMIT 1", (pid, tid))
            if tr and (tr[0]["ts"] or 0) >= last_stop:
                ev = _uj(tr[0]["data"], {}) or {}
                # v0.121.7 coordinators record it in the transition; older: unknown
                recovery = {"kind": "unblock", "reset_attempts": ev.get("reset_attempts"),
                            "by": tr[0]["actor"],
                            "ts": tr[0]["ts"], "status": "applied", "action_id": None,
                            "resolution": _s(ev.get("resolution"), 300)}
        if recovery is None and (extra or rg.get("status") == "reset"):
            # the bridge forwards retry_guidance only if it has it; never inferred
            recovery = {"kind": "retry_guidance_" + ("extra_attempt" if extra else "reset"),
                        "reset_attempts": not extra, "by": rg.get("persona"),
                        "ts": None, "status": rg.get("status"), "action_id": None,
                        "resolution": _s(rg.get("summary"), 300)}
        budget = (mx + extra) if mx else None
        exhausted = bool(budget and used >= budget)
        if not mx:
            label = f"{used} / ? attempts"
        else:
            label = f"{used}/{mx} attempts used" + (" (+1 guided extra attempt)" if extra else "")
            if recovery and recovery.get("reset_attempts"):
                label += " · operator recovery authorized (fresh budget)"
            elif recovery and recovery["kind"].startswith("retry_guidance"):
                label += " · recovery authorized (retry-guidance extra attempt)"
            elif recovery:
                label += " · operator unblocked (attempt count kept)"
            elif exhausted and state in ("BLOCKED", "FAILED"):
                label += " · budget exhausted, stopped"
            elif exhausted:
                label += " · final attempt in progress"
        return {"current_sha": current, "current_source": current_src, "previous_run": previous,
                "checks": checks, "review": review, "build": self._build_continuing(d, eff),
                "attempts": {"used": used, "max": mx, "extra": extra, "exhausted": exhausted,
                             "label": label},
                "recovery": recovery}

    @staticmethod
    def _build_continuing(d: dict, eff: str) -> Optional[dict]:
        """BUILD continuing (committed partial BUILD progress, not a failure):
        only what the bridge derived from the engine's own transition record
        (build_continuing), bounded, and only while the task is still in the
        BUILD loop. Not an attempt and not a decision."""
        b = d.get("build_continuing")
        if not isinstance(b, dict) or eff not in ("CHANGES_REQUIRED", "IMPLEMENTING",
                                                  "AWAITING_HUMAN"):
            return None
        steps = [_s(x, 240) for x in (b.get("steps") if isinstance(b.get("steps"), list)
                                      else [])[:12] if isinstance(x, str)]
        n = _count(b.get("open_steps")) or len(steps)
        tot = b.get("total_steps")
        # the plan's BUILD row count (bridge >= v0.128); None = not reported
        tot = tot if isinstance(tot, int) and not isinstance(tot, bool) and 0 < tot <= 10000 else None
        return {"open_steps": n, "steps": steps, "truncated": b.get("truncated") is True,
                "total_steps": tot,
                "head_sha": _s(b.get("head_sha"), 64), "ts": _f(b.get("ts"))}

    @staticmethod
    def _background_view(d: dict, eff: str) -> Optional[dict]:
        """Background work the bridge reported (the fast lane's studio gate or
        vision batches: not Kilo sessions), bounded and typed for the page.
        Only while VERIFYING; None otherwise. `done`/`total` are parsed from the
        gate's "84/110" progress counter when it has that shape."""
        b = d.get("background")
        if not isinstance(b, dict) or eff != "VERIFYING" or b.get("kind") not in ("gate", "vision"):
            return None
        num = lambda v: v if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 else None  # noqa: E731
        out = {"kind": b["kind"], "head": _s(b.get("head"), 64), "started_ts": num(b.get("started_ts")),
               "updated_ts": num(b.get("updated_ts"))}
        if b["kind"] == "gate":
            prog = _s(b.get("progress"), 40)
            m = re.match(r"^\s*(\d{1,7})\s*/\s*(\d{1,7})\s*$", prog)
            done, total = (int(m.group(1)), int(m.group(2))) if m else (None, None)
            out.update(phase=_s(b.get("phase"), 60), progress=prog, done=done,
                       total=total if total else None, limit_s=num(b.get("limit_s")),
                       playing=b.get("playing") is True, log=_s(b.get("log"), 400),
                       run_id=_s(b.get("run_id"), 120))
        else:
            out.update({k: num(b.get(k)) for k in ("batch", "batches", "frames", "total_frames",
                                                    "done", "changes", "more_findings")})
            out["findings"] = [_s(f, 300) for f in (b.get("findings") if isinstance(
                b.get("findings"), list) else [])[:8] if isinstance(f, str)]
            out["persona"] = _s(b.get("persona"), 120)
        return out

    @staticmethod
    def _tests_view(d: dict, eff: str) -> Optional[list]:
        """Test runs in progress with live counts (the coordinator's live_tests:
        its own Lune runs and the session's Lune / gate / Studio CALL runs), bounded
        for the progress bars. Only while a session or the checks can be running."""
        rows = d.get("live_tests")
        if eff not in ("IMPLEMENTING", "VERIFYING", "CLOSING") or not isinstance(rows, list):
            return None
        num = lambda v: v if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 else None  # noqa: E731
        out = []
        for r in rows[:8]:
            if not isinstance(r, dict):
                continue
            row = {"name": _s(r.get("name"), 80), "state": _s(r.get("state"), 30),
                   "source": _s(r.get("source"), 20), "file": _s(r.get("file"), 200),
                   "estimated": r.get("estimated") is True,
                   **{k: num(r.get(k)) for k in ("done", "total", "pass", "fail", "seconds",
                                                 "started_ts", "updated_ts", "cached")}}
            if row["total"] is not None and (row["done"] or 0) > row["total"]:
                row["total"] = None
            out.append(row)
        return out or None

    def _safe_task_view(self, task: dict) -> dict:
        try:
            return self.task_view(task)
        except Exception as e:                                    # noqa: BLE001
            return {"error": f"task view unavailable: {type(e).__name__}"}

    # raw lifecycle lists the task_view already normalizes: the overview and the
    # live feed send task_view only (the /tasks/{p}/{t}/view route has both views)
    RAW_LIFECYCLE_KEYS = ("readiness", "obligations", "evidence", "recovered",
                          "finding_history", "budgets", "decisions", "memory", "lead",
                          "checks_first")

    def _with_views(self, r: dict) -> dict:
        r["verification_view"] = self._safe_view(r)
        r["task_view"] = self._safe_task_view(r)
        if not r["task_view"].get("error"):
            r["data"] = {k: v for k, v in (r.get("data") or {}).items()
                         if k not in self.RAW_LIFECYCLE_KEYS}
        return r

    _OB_DONE = ("verified", "waived", "superseded", "done", "waived_by_human")
    @staticmethod
    def _grants_view(v) -> dict:
        """The bridge's `scope_grants` for the page: the files added to the sprint's list, newest first."""
        v = v if isinstance(v, dict) else {}
        files = [x for x in (v.get("files") if isinstance(v.get("files"), list) else [])[:40] if isinstance(x, dict)]
        n = v.get("total")
        return {"total": n if type(n) is int and 0 <= n < 10 ** 6 else len(files), "files": [
            {**{k: _s(x.get(k), 300) for k in ("path", "reason", "rule", "actor")},
             "ts": x["ts"] if type(x.get("ts")) in (int, float) and 0 < x["ts"] < 1e11 else None} for x in files]}

    CHECKS_FIRST_STAGES = ("writing", "revising", "agreed", "not_agreed", "skipped", "changing")
    CHECKS_DONE_RESULTS = ("PASS", "FAIL", "UNKNOWN", "OWED", "NOT RUN")

    @classmethod
    def _checks_done_view(cls, v) -> Optional[dict]:
        """How a sprint's agreed checks came out (checks_done.view): known keys only, each bounded."""
        if not isinstance(v, dict) or not v:
            return None
        rows = lambda x, n: x[:n] if isinstance(x, list) else []                     # noqa: E731
        res = lambda x: x if x in cls.CHECKS_DONE_RESULTS else "UNKNOWN"             # noqa: E731
        n = v.get("looks")
        return {"mode": "on" if v.get("mode") == "on" else "trial", "result": res(v.get("result")),
                "commit": _s(v.get("commit"), 64), "held": v.get("held") is True,
                "looks": n if type(n) is int and 0 <= n < 1000 else 0,
                "none": [_s(x, 20) for x in rows(v.get("none"), 40)],
                **({"none_why": why} if (why := {_s(k, 20): _s(x, 300) for k, x in rows(
                    list(v["none_why"].items()) if isinstance(v.get("none_why"), dict) else 0, 40)}) else {}),
                **{k: got for k in ("added", "behind") if (got := [_s(x, 300) for x in rows(v.get(k), 12)])},
                "points": [{"label": _s(p.get("label"), 20), "result": res(p.get("result")),
                            "why": _s(p.get("why"), 300), "waived": p.get("waived") is True,
                            **({"from": _s(p["from"], 12)} if p.get("from") else {}),
                            "files": [_s(f, 300) for f in rows(p.get("files"), 4)]}
                           for p in rows(v.get("points"), 40) if isinstance(p, dict)]}

    @staticmethod
    def _example_view(v) -> Optional[dict]:
        """The bridge's `work_example` for the page (work_cards.view), known keys only, each bounded."""
        if not isinstance(v, dict) or not v:
            return None
        n = v.get("sessions")
        near = v.get("near") if isinstance(v.get("near"), list) else []
        return {**{k: _s(v.get(k), m) for k, m in (("mode", 10), ("card", 160), ("text", 4000), ("rule", 20),
                                                   ("reason", 600))},
                "sessions": n if isinstance(n, int) and 0 <= n < 10 ** 6 else 0, "hidden": v.get("hidden") is True,
                "near": [{"card": _s(x.get("card"), 160), "why": _s(x.get("why"), 200),
                          "score": x["score"] if type(x.get("score")) in (int, float) and abs(x["score"]) < 1e6 else None,
                          "shared": [_s(f, 300) for f in (x.get("shared") if isinstance(x.get("shared"), list) else [])[:2]]}
                         for x in near[:4] if isinstance(x, dict)]}

    @classmethod
    def _checks_first_view(cls, v) -> Optional[dict]:
        """The bridge's `checks_first` for the page: known keys only, each bounded. None when
        the coordinator reported none (the setting is off, or an older coordinator)."""
        if not isinstance(v, dict) or not v:
            return None
        text = lambda k, n: str(v.get(k) or "")[:n]                                  # noqa: E731
        many = lambda k, n, each: [str(x)[:each] for x in (v.get(k) if isinstance(v.get(k), list)  # noqa: E731
                                                          else [])[:n]]
        stage = text("stage", 20)
        try:
            back = max(0, min(9, int(v.get("sent_back") or 0)))
        except (TypeError, ValueError, OverflowError):
            back = 0
        reqs = []
        for r in (v.get("requests") if isinstance(v.get("requests"), list) else [])[:6]:
            if isinstance(r, dict):
                cut = lambda k, n: str(r.get(k) or "")[:n]                           # noqa: E731
                try:
                    n = max(0, min(99, int(r.get("n") or 0)))
                except (TypeError, ValueError, OverflowError):
                    n = 0
                ans = cut("answer", 5)
                reqs.append({"n": n, "file": cut("file", 300), "check": cut("check", 600),
                             "wrong": cut("wrong", 600), "should": cut("should", 600),
                             "answer": ans if ans in ("yes", "no") else "", "who": cut("who", 80),
                             "why": cut("why", 600),
                             # True: made; False: agreed and not made; None: not there yet
                             "changed": r.get("changed") if isinstance(r.get("changed"), bool) else None,
                             "change_note": cut("change_note", 200)})
        return {"stage": stage if stage in cls.CHECKS_FIRST_STAGES else "", "group": text("group", 10),
                "answered": v.get("answered") is True, "locked": v.get("locked") is True,
                "retried": v.get("retried") is True, "requests": reqs,
                "why": text("why", 400), "commit": text("commit", 64), "files": many("files", 20, 300),
                "labels": many("labels", 40, 20), "reader": text("reader", 80), "note": text("note", 200),
                "remarks": many("remarks", 12, 400), "sent_back": back, "red_first": text("red_first", 700),
                **({"file_stops": min(n, 99), "stop_files": many("stop_files", 12, 300)}
                   if type(n := v.get("file_stops")) is int and n > 0 else {}),
                **({"done": done} if (done := cls._checks_done_view(v.get("done"))) else {})}

    def task_view(self, task: dict) -> dict:
        """The v0.122 sprint-management fields the bridge reported, normalized
        for the page: readiness, the required-work checklist, evidence per
        check, recovered results, repeated findings, budgets and decisions.
        Absent fields are reported as such (`reported`), never invented."""
        from . import training_quality
        d = task.get("data") or {}
        pid, tid = task.get("project_id"), task.get("task_id")
        lst = lambda v: [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []  # noqa: E731
        reported = [k for k in ("readiness", "obligations", "evidence", "recovered",
                                "finding_history", "budgets", "decisions") if k in d]
        ready = lst(d.get("readiness"))
        items = lst(d.get("obligations"))
        open_items = [x for x in items if x.get("status") not in self._OB_DONE]
        phases: dict[str, dict] = {}
        for x in items:
            ph = phases.setdefault(str(x.get("phase") or "?"), {"total": 0, "open": 0})
            ph["total"] += 1
            ph["open"] += x.get("status") not in self._OB_DONE
        nxt = next((x for x in open_items if x.get("next_action")), None)
        ev = d.get("evidence") if isinstance(d.get("evidence"), dict) else {}
        fh = d.get("finding_history") if isinstance(d.get("finding_history"), dict) else {}
        decs = lst(d.get("decisions"))
        live = {}
        for a in self.db.query("SELECT action_id, actor, status, payload, created_ts FROM cc_actions "
                               "WHERE project_id=? AND task_id=? AND kind='decision_answer' AND "
                               "status IN ('accepted','claimed','queued','delivered','applied') "
                               "ORDER BY created_ts", (pid, tid)):
            did = (_uj(a.get("payload"), {}) or {}).get("decision_id")
            if did:
                live[did] = {"action_id": a["action_id"], "status": a["status"], "by": a["actor"],
                             "ts": a["created_ts"]}
        for x in decs:
            # the page sends this back with an answer (bound to what it rendered)
            x["question_hash"] = _hash(x.get("question") or "")
            if x.get("decision_id") in live:
                x["answer_action"] = live[x["decision_id"]]
        state = task.get("state") or ""
        eff = (d.get("resume_state") or state) if state == "PAUSED" else state
        return {"reported": reported, "tables": d.get("lifecycle_tables") or [],
                "blocker_class": d.get("blocker_class"),
                # checks first: what the coordinator recorded of the sprint's checks (or why none)
                "checks_first": self._checks_first_view(d.get("checks_first")),
                # the worked example its sessions got (or would have got)
                "work_example": self._example_view(d.get("work_example")),
                "scope_grants": self._grants_view(d.get("scope_grants")),
                # committed partial BUILD progress (not an attempt, not a decision)
                "build": self._build_continuing(d, eff),
                # the fast lane's gate / vision batches (v0.130): not Kilo sessions
                "background": self._background_view(d, eff),
                "tests": self._tests_view(d, eff),
                "readiness": {"items": ready,
                              "failing": sum(1 for r in ready if r.get("ok") is not True
                                             and r.get("blocking")),
                              "unknown": sum(1 for r in ready if r.get("ok") is None)},
                "checklist": {"items": items, "total": len(items), "open": len(open_items),
                              "by_phase": phases,
                              "next_action": (nxt or {}).get("next_action") or d.get("next_action"),
                              "blocking": [x for x in open_items if x.get("blocking_reason")][:10]},
                "evidence": {"counts": ev.get("counts") or {}, "checks": lst(ev.get("checks")),
                             "chains": lst(ev.get("chains")), "more": ev.get("more") or 0},
                "recovered": lst(d.get("recovered")),
                "findings": {"items": lst(fh.get("findings")), "repairs": lst(fh.get("repairs")),
                             "repeated": fh.get("repeated") or 0,
                             "approach_changed": fh.get("approach_changed")},
                "budgets": d.get("budgets") if isinstance(d.get("budgets"), dict) else None,
                "decisions": {"open": [x for x in decs if x.get("status") == "open"],
                              "closed": [x for x in decs if x.get("status") != "open"][:15]},
                "memory": lst(d.get("memory")),
                # lead recovery (v0.123): None = no case for this task;
                # lead_reported false = the coordinator has no lead tables
                "lead": self._lead_view(pid, tid, d.get("lead")) if "lead" in d else None,
                "lead_reported": "lead" in d,
                # a finished sprint's own files (the coordinator's list, session_grades.py)
                "files": training_quality.sprint_files(self.db, pid, tid) if state == "COMPLETE" else None}

    def _lead_view(self, pid, tid, raw) -> Optional[dict]:
        """The bridge's `lead` field, bounded and typed for the page, with the
        operator's in-flight case actions."""
        if not isinstance(raw, dict) or not raw.get("case_id"):
            return None
        num = lambda v: v if isinstance(v, (int, float)) and not isinstance(v, bool) else None  # noqa: E731
        cid = _s(raw.get("case_id"), 120)
        st = _s(raw.get("state"), 30)
        cnt = {}
        rc = raw.get("counters") if isinstance(raw.get("counters"), dict) else {}
        for k, c in list(rc.items())[:12]:
            if isinstance(c, dict):
                cnt[_s(k, 40)] = {"used": num(c.get("used")), "max": num(c.get("max"))}
        acts = []
        for a in (raw.get("actions") if isinstance(raw.get("actions"), list) else [])[-30:]:
            if not isinstance(a, dict):
                continue
            files = a.get("scope_files") if isinstance(a.get("scope_files"), list) else []
            acts.append({"seq": num(a.get("seq")), "kind": _s(a.get("kind"), 60),
                         "actor": _s(a.get("actor"), 120), "revision": _s(a.get("revision"), 64),
                         "repo": _s(a.get("repo"), 200),
                         "scope_files": [_s(f, 300) for f in files[:40]],
                         "scope_more": _count(a.get("scope_more")),
                         "result": _s(a.get("result"), 800), "status": _s(a.get("status"), 20),
                         "ts": _f(a.get("ts"))})
        ca = raw.get("current_action") if isinstance(raw.get("current_action"), dict) else None
        up = raw.get("upgrade") if isinstance(raw.get("upgrade"), dict) else None
        live = []
        for a in self.db.query("SELECT action_id, kind, actor, status, created_ts FROM cc_actions "
                               "WHERE project_id=? AND task_id=? AND kind IN ("
                               + ",".join("?" * len(LEAD_ACTIONS)) + ") AND status IN "
                               "('accepted','claimed','queued','delivered') AND "
                               "json_extract(payload, '$.case_id')=? ORDER BY created_ts",
                               (pid, tid, *LEAD_ACTIONS, cid)):
            live.append({"action_id": a["action_id"], "kind": a["kind"], "status": a["status"],
                         "by": a["actor"], "ts": a["created_ts"]})
        return {"case_id": cid, "state": st, "known_state": st in LEAD_STATES,
                "active": st not in LEAD_TERMINAL,
                "classification": _s(raw.get("classification"), 40),
                "trigger": _s(raw.get("trigger"), 600),
                "fingerprint": _s(raw.get("fingerprint"), 120),
                "source_revision": _s(raw.get("source_revision"), 64),
                "decision_id": _s(raw.get("decision_id"), 120),
                "needs_human": raw.get("needs_human") is True,
                "lead_session_id": _s(raw.get("lead_session_id"), 160),
                "lead_model": _s(raw.get("lead_model"), 120),
                "current_action": {"kind": _s(ca.get("kind"), 60), "status": _s(ca.get("status"), 20),
                                   "seq": num(ca.get("seq")), "ts": _f(ca.get("ts")),
                                   "source": _s(ca.get("source"), 20)} if ca else None,
                "counters": cnt, "actions": acts,
                "upgrade": {"upgrade_id": _s(up.get("upgrade_id"), 120),
                            "status": _s(up.get("status"), 30),
                            "candidate_sha": _s(up.get("candidate_sha"), 64),
                            "prior_sha": _s(up.get("prior_sha"), 64),
                            "updated_ts": _f(up.get("updated_ts"))} if up else None,
                "paused": raw.get("paused") is True,
                "instructions_count": _count(raw.get("instructions_count")),
                "outcome": _s(raw.get("outcome"), 800),
                "created_ts": _f(raw.get("created_ts")), "updated_ts": _f(raw.get("updated_ts")),
                "pending_actions": live}

    def task_row(self, project: str, task: str, projects: list) -> dict:
        if projects and project not in projects:
            raise ControlError("unknown task", "not_found", 404)
        r = self.db.query_one("SELECT * FROM cc_tasks WHERE project_id=? AND task_id=?",
                              (project, task))
        if not r:
            raise ControlError("unknown task", "not_found", 404)
        r["data"] = _uj(r["data"], {})
        return r

    def task_view_for(self, project: str, task: str, projects: list) -> dict:
        r = self.task_row(project, task, projects)
        return {"project_id": project, "task_id": task, "state": r["state"],
                "received_ts": r["received_ts"], "view": self.task_view(r),
                "verification_view": self._safe_view(r), "server_ts": self.clock()}

    def task_helpers(self, project: str, task: str, projects: list) -> dict:
        """Ordinary and lane helper units of one task, with a display phase,
        the reason code and the disposition. A superset of /lanes' units."""
        r = self.task_row(project, task, projects)
        units = []
        for u in (r["data"].get("helpers") or []):
            # lane units (lane set) are listed once, from the lane observations
            if isinstance(u, dict) and not u.get("lane"):
                units.append({**u, "phase": helper_phase(u),
                              "disposition": u.get("feedback") or None, "kind_family": "ordinary"})
        lanes = []
        for x in self.db.query("SELECT unit_id, status, data FROM cc_lane_units WHERE project_id=? "
                               "AND task_id=?", (project, task)):
            dd = _uj(x["data"], {}) or {}
            u = {k: dd.get(k) for k in ("unit_id", "lane", "kind", "responsibility", "persona",
                                        "backend", "session_id", "reason", "reason_code",
                                        "next_eligible", "feedback", "started_ts", "finished_ts",
                                        "tokens")}
            u["kind_family"] = "lane"
            u.update(unit_id=x["unit_id"], status=x["status"])
            u["phase"] = helper_phase({**u, "phase": dd.get("phase")})
            u["disposition"] = u.get("feedback")
            lanes.append(u)
        pending = [u["unit_id"] for u in units + lanes
                   if u.get("status") == "delivered" and u.get("disposition") in (None, "delivered")]
        return {"units": units, "lanes": lanes, "disposition_pending": pending,
                "server_ts": self.clock()}

    # a session's rows: its own project's, or rows with none (only a key with no limit can
    # send those); never rows another project's key sent under its id (v0.181.322)
    _OWN_ROWS = " AND (project_id=? OR COALESCE(project_id,'')='')"

    def session(self, session_id: str, projects: list) -> dict:
        r = self.db.query_one("SELECT * FROM cc_sessions WHERE session_id=?", (session_id,))
        if not r:
            b = self.db.query_one("SELECT * FROM work_sessions WHERE session_id=?", (session_id,))
            if not b:
                raise ControlError("unknown session", "not_found", 404)
            r = {"session_id": session_id, "project_id": b["project_id"], "task_id": b["task_id"],
                 "run_id": b["run_id"], "role": b["role"], "parent_id": b["parent_session_id"],
                 "model": b["persona"], "binding_only": True, "data": "{}"}
        if projects and r.get("project_id") not in projects:
            raise ControlError("unknown session", "not_found", 404)
        s = self._session_out(r)
        # v0.181.322: rows another project's key sent under this session's id never show
        own, sp = self._OWN_ROWS, (r.get("project_id") or "",)
        s["children"] = [self._session_out(c) for c in self.db.query(
            f"SELECT * FROM cc_sessions WHERE parent_id=?{own} ORDER BY created_ts",
            (session_id, *sp))]
        s["messages"] = []
        for m in self.db.query(f"SELECT * FROM cc_messages WHERE session_id=?{own} ORDER BY "
                               "created_ts", (session_id, *sp)):
            m["data"] = _uj(m["data"], {})
            s["messages"].append(m)
        s["todo"] = self.snapshot("todo", s.get("project_id") or "", session_id)
        s["pending"] = self.db.query(f"SELECT * FROM cc_pending WHERE session_id=? AND "
                                     f"status='open'{own}", (session_id, *sp))
        for p in s["pending"]:
            p["data"] = _uj(p["data"], {})
        s["foundry"] = self.foundry_facts(session_id)
        s["persona"] = self.persona_limits(s.get("model") or "")
        at = s.get("last_activity_ts") if s.get("ended_ts") else 0
        s["kilo_config"] = self.snapshot("config", s.get("project_id") or "", "", at or 0)
        return s

    def persona_limits(self, name: str) -> Optional[dict]:
        """Foundry's declaration for the persona Kilo asked for (a declaration,
        not proof of what the served model holds)."""
        if not name:
            return None
        try:
            r = self.db.query_one("SELECT virtual_name, context_window, max_output_tokens, "
                                  "reasoning_effort, pinned_models, enabled FROM personas WHERE "
                                  "virtual_name=?", (name,))
        except Exception:                                        # noqa: BLE001
            return None
        if r:
            r["pinned_models"] = _uj(r.get("pinned_models"), [])
            r["source"] = "Foundry persona declaration"
        return r

    def task_totals(self, project: str, task: str, projects: list) -> dict:
        """Task-wide totals from two separate ledgers, never added together:
        Kilo's per-message token counts and Foundry's measured calls."""
        if projects and project not in projects:
            raise ControlError("unknown task", "not_found", 404)
        k = {"messages": 0, "input": 0, "output": 0, "reasoning": 0, "cache_read": 0,
             "cache_write": 0, "cost": 0.0, "sessions": 0}
        sids = [r["session_id"] for r in self.db.query(
            "SELECT session_id FROM cc_sessions WHERE project_id=? AND task_id=?", (project, task))]
        k["sessions"] = len(sids)
        for sid in sids:
            for m in self.db.query(f"SELECT data FROM cc_messages WHERE session_id=? AND "
                                   f"role='assistant'{self._OWN_ROWS}", (sid, project)):
                d = _uj(m["data"], {}) or {}
                t = d.get("tokens") or {}
                k["messages"] += 1
                for f in ("input", "output", "reasoning", "cache_read", "cache_write"):
                    k[f] += int(t.get(f) or 0)
                k["cost"] += float(d.get("cost") or 0)
        f = {"calls": 0, "input_tokens": 0, "output_tokens": 0, "denied": 0, "inflight": 0}
        for r in self.db.query("SELECT status, COALESCE(input_tokens,0) AS i, "
                               "COALESCE(output_tokens,0) AS o FROM usage_events WHERE "
                               "project_id=? AND work_task_id=?", (project, task)):
            if r["status"] == "denied":
                f["denied"] += 1
            elif r["status"] == "reserved":
                f["inflight"] += 1
            elif r["status"] in ("settled", "error"):
                f["calls"] += 1
                f["input_tokens"] += r["i"]
                f["output_tokens"] += r["o"]
        return {"kilo": {**k, "source": "Kilo per-message tokens (cc_messages), assistant turns"},
                "foundry": {**f, "source": "Foundry budget ledger (usage_events), measured"},
                "note": "Two views of the same inference; do not add them."}

    def parts(self, session_id: str, projects: list, after_seq: int = 0, before_ts: float = 0,
              limit: int = 200) -> dict:
        s = self.db.query_one("SELECT project_id FROM cc_sessions WHERE session_id=?", (session_id,))
        if projects and (not s or s["project_id"] not in projects):
            raise ControlError("unknown session", "not_found", 404)
        limit = max(1, min(500, int(limit or 200)))
        own = self._OWN_ROWS if s else ""
        sp = ((s or {}).get("project_id") or "",) if s else ()
        if before_ts:
            rows = self.db.query(f"SELECT * FROM cc_parts WHERE session_id=? AND ts < ?{own} "
                                 "ORDER BY ts DESC LIMIT ?", (session_id, before_ts, *sp, limit))
            rows.reverse()
        else:
            rows = self.db.query(f"SELECT * FROM cc_parts WHERE session_id=? AND seq > ?{own} "
                                 "ORDER BY ts DESC LIMIT ?", (session_id, after_seq, *sp, limit))
            rows.reverse()
        older = bool(rows) and bool(self.db.query_one(
            f"SELECT 1 AS x FROM cc_parts WHERE session_id=? AND ts < ?{own} LIMIT 1",
            (session_id, rows[0]["ts"], *sp)))
        return {"parts": [self._part_out(r) for r in rows], "has_older": older,
                "seq": self.last_seq()}

    @staticmethod
    def _part_out(r: dict) -> dict:
        d = _uj(r.get("data"), {})
        return {"part_id": r["part_id"], "message_id": r["message_id"], "session_id": r["session_id"],
                "kind": r["kind"], "ts": r["ts"], "text": r["text"] if r["kind"] in (
                    "text", "reasoning", "retry", "error") else "", "data": d, "seq": r["seq"]}

    def search(self, q: str, projects: list, project: str = "", session: str = "",
               kind: str = "", limit: int = 50, offset: int = 0) -> dict:
        q = (q or "").strip()[:200]
        if len(q) < 2:
            raise ControlError("search needs at least 2 characters")
        where, args = ["text LIKE ? ESCAPE '\\'"], [
            "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"]
        if project:
            where.append("project_id=?")
            args.append(project)
        if session:
            where.append("session_id=?")
            args.append(session)
        if kind in PART_KINDS:
            where.append("kind=?")
            args.append(kind)
        pf, pa = self._pfilter(projects)
        limit = max(1, min(100, int(limit or 50)))
        rows = self.db.query("SELECT part_id, session_id, project_id, kind, ts, text FROM cc_parts "
                             "WHERE " + " AND ".join(where) + pf + " ORDER BY ts DESC LIMIT ? OFFSET ?",
                             (*args, *pa, limit + 1, max(0, int(offset or 0))))
        out = []
        for r in rows[:limit]:
            t = r.pop("text") or ""
            i = t.lower().find(q.lower())
            r["snippet"] = ("…" if i > 80 else "") + t[max(0, i - 80): i + len(q) + 120]
            out.append(r)
        return {"results": out, "more": len(rows) > limit, "offset": offset, "limit": limit}

    def snapshot(self, kind: str, project: str, session: str = "", at: float = 0) -> Optional[dict]:
        """Latest snapshot (or the one in force at `at`): dated, with its source
        time and when it was last confirmed unchanged."""
        args = [kind, project or "", session or ""]
        sql = "SELECT * FROM cc_snapshots WHERE kind=? AND project_id=? AND session_id=?"
        if at:
            sql += " AND source_ts <= ?"
            args.append(at)
        r = self.db.query_one(sql + " ORDER BY id DESC LIMIT 1", args)
        if not r:
            return None
        r["data"] = _uj(r["data"], {})
        return r

    def snapshot_by_id(self, sid: int) -> Optional[dict]:
        r = self.db.query_one("SELECT * FROM cc_snapshots WHERE id=?", (sid,))
        if r:
            r["data"] = _uj(r["data"], {})
        return r

    def foundry_facts(self, session_id: str, limit: int = 60) -> dict:
        """Foundry's own measured records for one Kilo session (x-session-id is
        the causal link). Each figure carries its source."""
        reqs = self.db.query(
            "SELECT r.id, r.request_id, r.ts, r.persona, r.client_model, r.mode, r.served_model, "
            "r.served_backend, r.routing, r.attempts, r.retries, r.outcome, r.status, r.duration_ms, "
            "r.est_cost_usd, r.models_used, r.error, p.prompt_tokens, p.completion_tokens, "
            "p.cached_tokens, p.reasoning_tokens, p.decode_tps, p.prefill_tps, p.decode_ms, "
            "p.prefill_ms, p.ttft_ms, p.eff_tps, p.wall_ms, p.start_ms, p.router_ms, p.timing_src, "
            "p.cache_hit_pct FROM request_log r LEFT JOIN perf_samples p ON p.request_id = "
            "r.request_id AND r.request_id IS NOT NULL WHERE r.session_id=? ORDER BY r.id DESC "
            "LIMIT ?", (session_id, limit))
        for r in reqs:
            mu = _uj(r.pop("models_used"), []) or []
            r["route_attempts"] = [{k: m.get(k) for k in ("model", "backend", "error", "ok")
                                    if isinstance(m, dict)} for m in mu][:8]
            r["error"] = _s(r.get("error"), 300)
        inflight = self.db.query("SELECT request_id, ts, persona, backend, model, account, est_tokens "
                                 "FROM usage_events WHERE session_id=? AND status='reserved' "
                                 "ORDER BY ts DESC LIMIT 20", (session_id,))
        denied = self.db.query("SELECT ts, persona, backend, model, rule, detail FROM usage_events "
                               "WHERE session_id=? AND status='denied' ORDER BY ts DESC LIMIT 20",
                               (session_id,))
        media = self.db.query("SELECT id, created_ts, finished_ts, op, status, model, backend, "
                              "persona, error FROM media_jobs WHERE session_id=? ORDER BY created_ts "
                              "DESC LIMIT 20", (session_id,))
        tot = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0,
               "decode_tokens": 0, "decode_ms": 0.0}
        for r in reqs:
            tot["calls"] += 1
            for k in ("prompt_tokens", "completion_tokens", "cached_tokens"):
                tot[k] += int(r.get(k) or 0)
            if r.get("decode_ms") and r.get("completion_tokens"):
                tot["decode_tokens"] += int(r["completion_tokens"])
                tot["decode_ms"] += float(r["decode_ms"])
        tot["decode_tps_weighted"] = (round(tot["decode_tokens"] / (tot["decode_ms"] / 1000), 2)
                                      if tot["decode_ms"] else None)
        tot["cache_hit_pct"] = (round(100 * tot["cached_tokens"] / tot["prompt_tokens"], 1)
                                if tot["prompt_tokens"] else None)
        return {"source": "Foundry ledger (request_log + perf_samples + usage_events + media_jobs, "
                          "joined by x-session-id / request_id)",
                "requests": reqs, "inflight": inflight, "denied": denied, "media": media,
                "totals": tot, "window": f"last {limit} requests"}

    def _check_lineage(self, nodes: dict, edge, projects: list, project: str = "",
                       task: str = "") -> None:
        """The coordinator's background checks (verify / closeout: done_check, gate
        binding, the Lune suite...) from the live coordinators' heartbeats, so the
        activity view never says "nothing running" while they run (2026-10-27)."""
        admins, users = [], []
        for src in self.sources(projects):
            if src.get("kind") != "coordinator":
                continue
            dd = src.get("detail") if isinstance(src.get("detail"), dict) else \
                _uj(src.get("detail"), {})
            if (dd or {}).get("user_key"):
                users.append(dd)                 # a user's coordinator: its own projects' checks
            else:
                admins.append((src.get("last_seen") or 0, bool(src.get("fresh")), dd))
        if not admins and not users:
            return
        # every live one (several workstations), the newest last: it wins for a task both report
        admins.sort(key=lambda x: x[0])
        checks = []
        for dd in ([x[2] for x in admins if x[1]] or [admins[-1][2]] if admins else []) + users:
            checks += [x for x in ((dd or {}).get("checks") or []) if isinstance(x, dict)]
        d = {"checks": checks}
        state_of = {"running": "active", "PASS": "completed", "PASS (reused)": "completed",
                    "FAIL": "failed", "UNKNOWN": "failed", "error": "failed"}
        for run in (d or {}).get("checks") or []:
            pid, tid = run.get("project") or "", run.get("task") or ""
            if (projects and pid not in projects) or (project and pid != project) or                     (task and tid != task):
                continue
            rn = f"chk:{pid}:{tid}"
            secs = int(run.get("seconds") or 0)
            nodes[rn] = {"id": rn, "kind": "checks",
                         "label": f"{tid} {run.get('kind') or 'verify'} checks {secs // 60}m",
                         "ref": {"task": tid, "head": run.get("head")}}
            edge("coordinator", rn, "checks", "active", {"task": tid, "head": run.get("head")})
            for c in run.get("checks") or []:
                cn = f"{rn}:{c.get('name')}"
                cs = int(c.get("seconds") or 0)
                dur = f"{cs // 60}m{cs % 60:02d}s" if cs >= 60 else f"{cs}s"
                cnt = ""
                if c.get("done") is not None:
                    cnt = f" {c['done']}" + (f"/{c['total']}" if c.get("total") else "") +                         (f" ({c['fail']} fail)" if c.get("fail") else "")
                nodes[cn] = {"id": cn, "kind": "check",
                             "label": f"{c.get('name')} {c.get('state')}{cnt} {dur}",
                             "ref": {"task": tid, "check": c.get("name")}}
                edge(rn, cn, "check", state_of.get(str(c.get("state")), "completed"),
                     {"task": tid, "check": c.get("name"), "state": c.get("state")})

    def route_graph(self, projects: list, project: str = "", task: str = "",
                    minutes: float = 30) -> dict:
        """Nodes and edges from causal ids only. An edge is `active` only while
        Foundry holds a reserved (in-flight) ledger row or a running media job."""
        now = self.clock()
        since = now - minutes * 60
        pf, pa = self._pfilter(projects)
        where = " AND project_id=?" if project else ""
        wa = (project,) if project else ()
        if task:
            where += " AND task_id=?"
            wa += (task,)
        sess = [self._session_out(r) for r in self.db.query(
            f"SELECT * FROM cc_sessions WHERE COALESCE(last_activity_ts, created_ts, 0) >= ?"
            f"{where}{pf} ORDER BY created_ts", (since, *wa, *pa))]
        ids = [s["session_id"] for s in sess]
        nodes: dict[str, dict] = {"coordinator": {"id": "coordinator", "kind": "coordinator",
                                                  "label": "Coordinator"}}
        edges: dict[str, dict] = {}

        def edge(a, b, kind, state, ref, label=""):
            k = f"{a}->{b}"
            e = edges.setdefault(k, {"id": k, "from": a, "to": b, "kind": kind, "state": state,
                                     "refs": [], "label": label, "count": 0})
            e["count"] += 1
            rank = {"active": 5, "queued": 4, "failed": 3, "fallback": 2, "deferred": 2,
                    "waiting": 2, "completed": 1, "stale": 0}
            if rank.get(state, 0) > rank.get(e["state"], 0):
                e["state"] = state
            if len(e["refs"]) < 30:
                e["refs"].append(ref)

        for s in sess:
            sid = s["session_id"]
            nodes[f"s:{sid}"] = {"id": f"s:{sid}", "kind": "session", "label":
                                 f"{s.get('role') or 'session'} {sid[-8:]}", "ref": {"session": sid},
                                 "status": s.get("status")}
            parent = s.get("parent_id")
            if parent and parent in ids:
                edge(f"s:{parent}", f"s:{sid}", "delegation",
                     "active" if s.get("status") in ("busy", "retry") else "completed",
                     {"session": sid})
            elif not parent:
                edge("coordinator", f"s:{sid}", "lifecycle",
                     "active" if s.get("status") in ("busy", "retry") else "completed",
                     {"session": sid})
        if ids:
            qmarks = ",".join("?" * len(ids))
            for r in self.db.query(f"SELECT request_id, session_id, persona, served_backend, "
                                   f"served_model, outcome, status, attempts, models_used, ts FROM "
                                   f"request_log WHERE session_id IN ({qmarks}) ORDER BY id DESC "
                                   f"LIMIT 400", ids):
                pnode = f"p:{r['persona'] or '?'}"
                nodes.setdefault(pnode, {"id": pnode, "kind": "persona", "label": r["persona"] or "?"})
                bnode = f"b:{r['served_backend'] or '?'}"
                nodes.setdefault(bnode, {"id": bnode, "kind": "backend",
                                         "label": r["served_backend"] or "?"})
                mnode = f"m:{r['served_backend']}/{r['served_model']}"
                nodes.setdefault(mnode, {"id": mnode, "kind": "model", "label": r["served_model"] or "?"})
                ok = (r.get("status") or "ok") == "ok" and r.get("outcome") in (None, "", "ok")
                mu = _uj(r.get("models_used"), []) or []
                fell = len(mu) > 1 or int(r.get("attempts") or 1) > 1
                ref = {"request": r["request_id"], "session": r["session_id"]}
                edge(f"s:{r['session_id']}", pnode, "inference", "completed" if ok else "failed", ref)
                edge(pnode, bnode, "inference", ("fallback" if fell else "completed") if ok
                     else "failed", ref, "fallback" if fell else "")
                edge(bnode, mnode, "inference", "completed" if ok else "failed", ref)
                for m in mu[:-1] if fell else []:
                    if isinstance(m, dict) and m.get("backend"):
                        fb = f"b:{m['backend']}"
                        nodes.setdefault(fb, {"id": fb, "kind": "backend", "label": m["backend"]})
                        edge(pnode, fb, "inference", "failed", {**ref, "error": _s(m.get("error"), 200)},
                             "failed attempt")
            for r in self.db.query(f"SELECT request_id, session_id, persona, backend, model, ts FROM "
                                   f"usage_events WHERE status='reserved' AND session_id IN ({qmarks})",
                                   ids):
                pnode = f"p:{r['persona'] or '?'}"
                bnode = f"b:{r['backend'] or '?'}"
                mnode = f"m:{r['backend']}/{r['model']}"
                for n, k, lab in ((pnode, "persona", r["persona"]), (bnode, "backend", r["backend"]),
                                  (mnode, "model", r["model"])):
                    nodes.setdefault(n, {"id": n, "kind": k, "label": lab or "?"})
                ref = {"request": r["request_id"], "session": r["session_id"], "inflight": True}
                edge(f"s:{r['session_id']}", pnode, "inference", "active", ref)
                edge(pnode, bnode, "inference", "active", ref)
                edge(bnode, mnode, "inference", "active", ref)
            for r in self.db.query(f"SELECT id, session_id, status, backend, model, op FROM media_jobs "
                                   f"WHERE session_id IN ({qmarks}) AND created_ts >= ?", (*ids, since)):
                jn = f"j:{r['id']}"
                nodes[jn] = {"id": jn, "kind": "media_job", "label": f"{r['op']} {r['id'][-6:]}",
                             "ref": {"media_job": r["id"]}}
                st = {"running": "active", "queued": "queued", "succeeded": "completed",
                      "failed": "failed", "cancelled": "failed"}.get(r["status"], "completed")
                edge(f"s:{r['session_id']}", jn, "media", st, {"media_job": r["id"]})
            # MCP / tool edges: only from tool parts whose server the bridge matched
            # to a configured MCP server name
            for r in self.db.query(f"SELECT p.part_id, p.session_id, p.data FROM cc_parts p "
                                   f"JOIN cc_sessions s ON s.session_id=p.session_id "
                                   f"WHERE p.kind='tool' AND p.session_id IN ({qmarks}) AND "
                                   f"p.ts >= ? AND (p.project_id=s.project_id OR "
                                   f"COALESCE(p.project_id,'')='') ORDER BY p.ts DESC "
                                   f"LIMIT 600", (*ids, since)):
                t = (_uj(r["data"], {}) or {}).get("tool") or {}
                srv = t.get("mcp_server")
                if not srv:
                    continue
                mn = f"mcp:{srv}"
                nodes.setdefault(mn, {"id": mn, "kind": "mcp", "label": srv})
                st = {"running": "active", "pending": "queued", "completed": "completed",
                      "error": "failed"}.get(t.get("status"), "completed")
                edge(f"s:{r['session_id']}", mn, "tool", st,
                     {"part": r["part_id"], "session": r["session_id"], "tool": t.get("name")})
        self._lane_lineage(nodes, edge, ids, since, where, wa, pf, pa)
        self._check_lineage(nodes, edge, projects, project, task)
        unassoc = self.db.query("SELECT id, op, status, backend, created_ts FROM media_jobs WHERE "
                                "(session_id IS NULL OR session_id='') AND created_ts >= ? LIMIT 20",
                                (since,)) if not projects else []     # they name no project
        return {"nodes": list(nodes.values()), "edges": list(edges.values()), "server_ts": now,
                "window_min": minutes, "unassociated_media": unassoc,
                "note": "Inference edges come from Foundry's request_log / usage_events joined by "
                        "x-session-id; MCP edges from tool calls whose name matched a configured "
                        "server; media edges from media_jobs.session_id. Nothing is joined by time "
                        "alone. 'active' = an in-flight ledger row or running job right now."}

    def _lane_lineage(self, nodes, edge, ids, since, where, wa, pf, pa) -> None:
        """artifact -> observer -> proposer -> primary -> recapture, from the
        coordinator's own unit/artifact ids. A unit edge is 'active' only while
        Foundry holds an in-flight ledger row for that unit's session (or Kilo
        reports the helper session busy); a running unit with neither is
        'waiting', never animated."""
        units = [dict(r, data=_uj(r["data"], {})) for r in self.db.query(
            f"SELECT * FROM cc_lane_units WHERE COALESCE(updated_ts, received_ts) >= ?{where}{pf}",
            (since, *wa, *pa))]
        if not units:
            return
        sids = [u["session_id"] for u in units if u["session_id"]]
        inflight = set()
        busy = set()
        if sids:
            q = ",".join("?" * len(sids))
            inflight = {r["session_id"] for r in self.db.query(
                f"SELECT DISTINCT session_id FROM usage_events WHERE status='reserved' AND "
                f"session_id IN ({q})", sids)}
            busy = {r["session_id"] for r in self.db.query(
                f"SELECT session_id FROM cc_sessions WHERE status IN ('busy','retry') AND "
                f"session_id IN ({q})", sids)}
        arts = {}
        for u in units:
            d = u["data"]
            un = f"u:{u['unit_id']}"
            nodes[un] = {"id": un, "kind": "lane_unit", "label": f"{u['lane']} {u['unit_id'][-6:]}",
                         "ref": {"unit": u["unit_id"], "session": u["session_id"]},
                         "status": u["status"], "feedback": d.get("feedback"),
                         "persona": d.get("persona"), "backend": d.get("backend")}
            st = LANE_STATUS_EDGE.get(u["status"], "completed")
            if u["status"] == "running" and (u["session_id"] in inflight or u["session_id"] in busy):
                st = "active"
            if d.get("feedback") in ("superseded", "expired"):
                st = "stale"
            ref = {"unit": u["unit_id"], "status": u["status"], "feedback": d.get("feedback"),
                   "reason": _s(d.get("reason"), 200)}
            if u["artifact_id"] and not u["parent_unit"]:
                an = f"a:{u['artifact_id']}"
                arts[u["artifact_id"]] = an
                nodes.setdefault(an, {"id": an, "kind": "artifact", "label":
                                      f"{_s(d.get('artifact_path') or 'capture', 40)} "
                                      f"gen {d.get('artifact_generation') or '?'}",
                                      "ref": {"artifact": u["artifact_id"]}})
                edge(an, un, "lineage", st, ref, "observe")
            if u["parent_unit"]:
                edge(f"u:{u['parent_unit']}", un, "lineage", st, ref, "propose")
            elif u["parent_session"] and u["parent_session"] in ids:
                edge(f"s:{u['parent_session']}", un, "lineage", st, ref, u["lane"])
            if u["session_id"] and u["session_id"] in ids:
                edge(un, f"s:{u['session_id']}", "lineage", st, ref, "session")
            if d.get("delivered_session"):
                tgt = f"s:{d['delivered_session']}"
                if d["delivered_session"] in ids:
                    edge(un, tgt, "delivery", "completed", ref,
                         d.get("feedback") if d.get("feedback") in ("integrated", "rejected",
                                                                    "deferred") else "delivered")
        for r in self.db.query(f"SELECT artifact_id, data FROM cc_artifacts WHERE "
                               f"received_ts >= ?{where}{pf}", (since, *wa, *pa)):
            d = _uj(r["data"], {})
            prev = d.get("prev_artifact")
            if prev and prev in arts and r["artifact_id"] in arts:
                edge(arts[prev], arts[r["artifact_id"]], "lineage", "completed",
                     {"artifact": r["artifact_id"]}, "recapture")

    def feed(self, after: int, projects: list, sessions: Optional[Iterable[str]] = None,
             limit: int = 300, own_only: bool = False) -> tuple[list[dict], int]:
        """Changes after a cursor, coalesced to the latest per entity, with the
        current entity. Parts are sent only for subscribed sessions. own_only (a user's
        session, v0.181.317): nothing without a project but the sources it may see."""
        pf, pa = self._pfilter(projects)
        if projects and own_only:
            pf = (f" AND (kind='source' OR project_id IN "
                  f"({','.join('?' * len(projects))}))")
        elif projects:
            pf = f" AND (project_id='' OR project_id IN ({','.join('?' * len(projects))}))"
        rows = self.db.query(f"SELECT MAX(seq) AS seq, kind, entity_id, session_id FROM cc_feed "
                             f"WHERE seq > ?{pf} GROUP BY kind, entity_id ORDER BY seq LIMIT ?",
                             (after, *pa, max(1, min(1000, limit))))
        subs = set(sessions or ())
        out = []
        last = after
        for r in rows:
            last = max(last, r["seq"])
            k, eid = r["kind"], r["entity_id"]
            if k in ("part", "message") and r["session_id"] not in subs:
                continue
            ent = self._entity(k, eid)
            if k == "action" and projects and (ent or {}).get("kind") in SLOT_POOL_ACTIONS:
                continue                 # an admin's order about a slot, perhaps another game's
            if k == "source" and projects and ent is not None and not set(
                    (ent.get("detail") or {}).get("projects") or []) & set(projects):
                continue
            if k == "source" and projects and ent is not None:
                ent = self._trim_source(ent, projects)
            if ent is not None:
                out.append({"seq": r["seq"], "kind": k, "id": eid, "entity": ent})
        return out, last

    def _entity(self, kind: str, eid: str):
        if kind == "part":
            r = self.db.query_one("SELECT * FROM cc_parts WHERE part_id=?", (eid,))
            return self._part_out(r) if r else None
        if kind == "message":
            r = self.db.query_one("SELECT * FROM cc_messages WHERE message_id=?", (eid,))
            if r:
                r["data"] = _uj(r["data"], {})
            return r
        if kind == "session":
            r = self.db.query_one("SELECT * FROM cc_sessions WHERE session_id=?", (eid,))
            return self._session_out(r) if r else None
        if kind == "task":
            p, _, t = eid.partition("/")
            r = self.db.query_one("SELECT * FROM cc_tasks WHERE project_id=? AND task_id=?", (p, t))
            if r:
                r["data"] = _uj(r["data"], {})
                self._with_views(r)
            return r
        if kind == "transition":
            p, t, n = eid.split("/", 2)
            r = self.db.query_one("SELECT * FROM cc_transitions WHERE project_id=? AND task_id=? "
                                  "AND src_id=?", (p, t, int(n)))
            if r:
                r["data"] = _uj(r["data"], {})
            return r
        if kind == "pending":
            r = self.db.query_one("SELECT * FROM cc_pending WHERE request_id=?", (eid,))
            if r:
                r["data"] = _uj(r["data"], {})
            return r
        if kind == "alert":
            return self.alert(eid)
        if kind == "action":
            return self.action_view(eid)
        if kind == "snapshot":
            return self.snapshot_by_id(int(eid))
        if kind == "lane_unit":
            r = self.db.query_one("SELECT * FROM cc_lane_units WHERE unit_id=?", (eid,))
            return ({**_uj(r["data"], {}), "unit_id": r["unit_id"], "status": r["status"]}
                    if r else None)
        if kind == "artifact":
            r = self.db.query_one("SELECT artifact_id, project_id, task_id, rel_path, generation, "
                                  "sha256, status, data, mime FROM cc_artifacts WHERE artifact_id=?",
                                  (eid,))
            return {**_uj(r.pop("data"), {}), **r} if r else None
        if kind == "build_run":
            r = self.db.query_one("SELECT run_id, project_id, task_id, ts FROM cc_build_runs "
                                  "WHERE run_id=?", (eid,))
            return dict(r) if r else None
        if kind == "lane_state":
            r = self.db.query_one("SELECT * FROM cc_lane_state WHERE project_id=?", (eid,))
            return {"project_id": eid, "paused": bool(r["paused"]), **_uj(r["data"], {})} \
                if r else None
        if kind == "project_status":
            r = self.db.query_one("SELECT * FROM cc_project_status WHERE project_id=?", (eid,))
            return self._project_status_out(r) if r else None
        if kind == "source":
            for s in self.sources():
                if s["source_id"] == eid:
                    return s
        return None

    # ------------------------------------------------------------------ operator sessions

    def login(self, key: str, client: Optional[dict], key_ref: str = "") -> dict:
        if not client or not ({"operator", "admin"} & set(client.get("scopes") or [])):
            raise ControlError("the control center needs a client key with the operator (or "
                               "admin) scope", "operator_key_required", 401)
        if "owner" in client["scopes"]:                          # v0.181.399: it only asks
            raise ControlError("an Owner key opens the Owner tools only; sign in with another key",
                               "operator_key_required", 401)
        token = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(24)
        now = self.clock()
        hours = self.settings()["session_hours"]
        self.db.execute("INSERT INTO cc_op_sessions (token_hash, actor, client_id, scopes, projects, "
                        "csrf, created_ts, expires_ts, last_seen, key_fp) VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (hashlib.sha256(token.encode()).hexdigest(), client["client_id"],
                         client["client_id"], _j(client.get("scopes") or []),
                         _j(client.get("projects") or []), csrf, now, now + hours * 3600, now,
                         key_fp(token, key_ref) if key_ref else ""))
        self.db.execute("DELETE FROM cc_op_sessions WHERE expires_ts < ?", (now,))
        return {"token": token, "csrf": csrf, "actor": client["client_id"],
                "expires_ts": now + hours * 3600, "projects": client.get("projects") or []}

    def op_session(self, token: str) -> Optional[dict]:
        if not token:
            return None
        r = self.db.query_one("SELECT * FROM cc_op_sessions WHERE token_hash=?",
                              (hashlib.sha256(token.encode()).hexdigest(),))
        if not r or (r["expires_ts"] or 0) < self.clock():
            return None
        r["scopes"] = _uj(r["scopes"], [])
        r["projects"] = _uj(r["projects"], [])
        return r

    def logout(self, token: str) -> None:
        self.db.execute("DELETE FROM cc_op_sessions WHERE token_hash=?",
                        (hashlib.sha256((token or "").encode()).hexdigest(),))

    def end_client_sessions(self, client_id: str) -> int:
        """v0.181.319: a rotated or deleted key's control-center sessions end at once (they
        kept working with the old key until they expired)."""
        return self.db.execute_count("DELETE FROM cc_op_sessions WHERE client_id=?",
                                     (str(client_id or ""),))

    def rate_ok(self, actor: str) -> bool:
        now = self.clock()
        per = self.settings()["rate_per_minute"]
        with self._rlock:
            hits = [t for t in self._rate.get(actor, []) if now - t < 60]
            if len(hits) >= per:
                self._rate[actor] = hits
                return False
            hits.append(now)
            self._rate[actor] = hits
        return True

    # drafts: kept server-side for the signed-in operator only (not in browser storage)

    def save_draft(self, actor: str, target: str, text: str) -> None:
        target = _s(target, 200)
        if not text:
            self.db.execute("DELETE FROM cc_drafts WHERE actor=? AND target=?", (actor, target))
            return
        self.db.execute("INSERT INTO cc_drafts (actor, target, text, updated_ts) VALUES (?,?,?,?) "
                        "ON CONFLICT(actor, target) DO UPDATE SET text=excluded.text, "
                        "updated_ts=excluded.updated_ts",
                        (actor, target, _cap(text, self.settings()["max_instruction_chars"])[0],
                         self.clock()))

    def drafts(self, actor: str) -> list[dict]:
        return self.db.query("SELECT target, text, updated_ts FROM cc_drafts WHERE actor=? ORDER BY "
                             "updated_ts DESC LIMIT 50", (actor,))

    # ------------------------------------------------------------------ actions

    def create_action(self, actor: str, projects: list, body: dict,
                      scopes: Optional[list] = None, role: str = "") -> dict:
        """Accept a typed operator action after checking it against what Foundry
        currently knows. The coordinator checks it again when it applies it."""
        kind = body.get("kind")
        if kind not in ACTION_KINDS:
            raise ControlError(f"kind must be one of {', '.join(ACTION_KINDS)}")
        limited = is_limited(role, projects, scopes)
        if limited and kind not in USER_ACTIONS:
            raise ControlError(f"{kind} is for admins", "admin_only", 403)
        idem = _s(body.get("idempotency_key"), 80)
        if len(idem) < 8:
            raise ControlError("idempotency_key (8+ chars) is required")
        asked = _request_hash(body)
        known = self._known_action(idem, projects, body, asked)
        if known:
            return known
        # what this key asks for, until its row says so (another call may come in between)
        mine = (asked, object())
        first = self._asking.setdefault(idem, mine)
        if first[0] != asked:
            raise ControlError(KEY_REUSED, "key_reused", 409)
        try:
            return self._stored_action(actor, projects, body, scopes, kind, idem, limited, asked)
        finally:
            if first is mine:                  # only the call that put it there takes it away
                self._asking.pop(idem, None)

    def _stored_action(self, actor, projects, body, scopes, kind, idem, limited, asked) -> dict:
        out = self._new_action(actor, projects, body, scopes, kind, idem, limited)
        if out.get("duplicate"):                 # another call with this key was faster
            return self._known_action(idem, projects, body, asked) or out
        # its own row only: a withdrawal answers with the action it cancelled
        self.db.execute("UPDATE cc_actions SET req_hash=? WHERE action_id=? AND idem_key=?",
                        (asked, out["action_id"], idem))
        return out

    def _known_action(self, idem: str, projects: list, body: dict, asked: str) -> Optional[dict]:
        """The action that was made under this key, when this is the same request sent again;
        409 when the key now comes with another one (v0.181.371: it was reported as done)."""
        r = self.db.query_one("SELECT action_id, project_id, kind, task_id, req_hash FROM "
                              "cc_actions WHERE idem_key=?", (idem,))
        if not r:
            return None
        if projects and r["project_id"] not in projects:
            raise ControlError("that idempotency_key was used before; send another one",
                               "forbidden", 403)
        was = r["req_hash"] or (self._asking.get(idem) or ("",))[0]
        # a row from before v0.181.371 has no hash: its kind, project and task are compared
        other = r["kind"] != body.get("kind") or (was != asked if was else any(
            _s(body.get(k), 120) and r[k] and _s(body.get(k), 120) != r[k]
            for k in ("project_id", "task_id")))
        if other:
            raise ControlError(KEY_REUSED, "key_reused", 409)
        return {**self.action_view(r["action_id"]), "duplicate": True}

    def _new_action(self, actor: str, projects: list, body: dict, scopes: Optional[list],
                    kind: str, idem: str, limited: bool) -> dict:
        pid, tid = _s(body.get("project_id"), 120), _s(body.get("task_id"), 120)
        if kind in PROJECT_ACTIONS:
            return self._create_project_action(actor, projects, body, scopes, kind, idem, pid, tid)
        if kind in TRACK_ACTIONS:
            return self._create_track_action(actor, projects, body, scopes, kind, idem, pid)
        if kind in ASSISTANT_ACTIONS:
            return self._create_assistant_action(actor, projects, body, scopes, kind, idem, pid)
        if kind in CLIENT_ACTIONS:
            return self._create_client_action(actor, projects, body, scopes, kind, idem)
        if kind in MEMORY_ACTIONS:
            return self._create_memory_action(actor, projects, body, scopes, kind, idem, pid)
        if kind in PLAYBOOK_ACTIONS:
            if projects:            # v0.181.317: the playbook is every project's
                raise ControlError("the playbook is shared by every project; it needs an "
                                   "operator session that is not restricted to projects",
                                   "forbidden", 403)
            return self._create_memory_action(actor, projects, body, scopes, kind, idem, pid)
        if kind in QUEUE_ACTIONS:
            return self._create_queue_action(actor, projects, body, scopes, kind, idem, pid, tid)
        if kind in KIT_ACTIONS and scopes is not None and not {"operator", "admin"} & set(
                scopes or []):
            raise ControlError("the kit actions need an operator session", "forbidden", 403)
        if kind in KIT_ACTIONS and projects and pid not in projects:
            raise ControlError("this operator may not act on that project", "forbidden", 403)
        if kind in KIT_ACTIONS and pid and not self.coordinator_online(pid):
            raise ControlError(f"no coordinator runs {pid} now (deploy its settings and start "
                               "its coordinator first)", "no_coordinator", 409)
        if kind in KIT_ACTIONS and pid and not self.coordinator_online(pid, KIT_FEATURE):
            # an older coordinator would leave it waiting (and run it once updated)
            raise ControlError(f"{pid}'s coordinator is older than v0.181.342 and cannot run "
                               "the kit from here; update it, or run kit status / kit upgrade "
                               "on its machine", "no_kit_feature", 409)
        if kind in REPLAY_ACTIONS and pid and not self.coordinator_online(pid, REPLAY_FEATURE):
            raise ControlError(f"{pid}'s coordinator does not run, or is older than v0.181.374 and has "
                               "no replay set", "no_replay_feature", 409)
        if kind in FIXED_ACTIONS and pid and not self.coordinator_online(pid, FIXED_FEATURE):
            raise ControlError(f"{pid}'s coordinator does not run, or is older than v0.181.434 and has "
                               "no fixed test tasks", "no_fixed_feature", 409)
        if kind in GRADE_ACTIONS and pid and not self.coordinator_online(pid, GRADE_FEATURE):
            raise ControlError(f"{pid}'s coordinator does not run, or is older than v0.181.421 and "
                               "cannot grade its finished sprints", "no_grade_feature", 409)
        if kind in EXAMPLE_ACTIONS and pid and not self.coordinator_online(pid, EXAMPLE_FEATURE):
            raise ControlError(f"{pid}'s coordinator does not run, or is older than v0.181.422 and has "
                               "no worked examples", "no_example_feature", 409)
        if kind in CARE_ACTIONS and pid and not self.coordinator_online(pid, kind):
            raise ControlError(f"{pid}'s coordinator does not run, or is older than v0.181.428 and "
                               "cannot check its notes", "no_care_feature", 409)
        if kind in PREP_ACTIONS or kind in KIT_ACTIONS or kind in REPLAY_ACTIONS or \
                kind in GRADE_ACTIONS or kind in EXAMPLE_ACTIONS or kind in CARE_ACTIONS or \
                kind in FIXED_ACTIONS:
            return self._create_prep_action(actor, projects, body, scopes, kind, idem, pid,
                                            limited)
        if kind in ORDER_ACTIONS:
            return self._create_order_action(actor, projects, body, scopes, kind, idem, pid,
                                             limited)
        if kind in EDITS_ACTIONS:
            return self._create_edits_action(actor, projects, body, scopes, kind, idem, pid)
        if not pid or not tid:
            raise ControlError("project_id and task_id are required")
        if projects and pid not in projects:
            raise ControlError("this operator may not act on that project", "forbidden", 403)
        task = self.db.query_one("SELECT * FROM cc_tasks WHERE project_id=? AND task_id=?", (pid, tid))
        if not task:
            raise ControlError(f"{pid}/{tid} has not been reported by the coordinator bridge",
                               "unknown_task", 404)
        tdata = _uj(task["data"], {})
        expected = dict(body.get("expected") or {})
        unbound = ("lanes", "decision_answer", "build_rerun", *LEAD_ACTIONS)
        if kind in unbound:
            # lanes: a project-wide switch the task id only routes; decision_answer:
            # bound to the decision itself (its open status), not the task state;
            # lead case actions: bound to the recovery case (its id and state)
            expected.pop("task_state", None)
        else:
            expected.setdefault("task_state", task["state"])
        if kind not in unbound and expected["task_state"] != task["state"]:
            raise ControlError(f"{tid} is now {task['state']} (you saw {expected['task_state']}); "
                               "review the current state first", "stale_state", 409,
                               current=task["state"])
        payload: dict = {}
        sid = _s(body.get("session_id") or tdata.get("session_id"), 160)
        rid = ""
        st = self.settings()
        if kind in ("answer_question", "reply_permission"):
            rid = _s(body.get("request_id"), 160)
            p = self.db.query_one("SELECT * FROM cc_pending WHERE request_id=?", (rid,))
            want = "question" if kind == "answer_question" else "permission"
            if not p or p["kind"] != want:
                raise ControlError(f"no pending {want} {rid!r}", "unknown_request", 404)
            if p["status"] != "open":
                cur = self.db.query("SELECT request_id FROM cc_pending WHERE session_id=? AND "
                                    "status='open'", (p["session_id"],))
                raise ControlError("that request is no longer pending (answered, cancelled or "
                                   "replaced); your draft is kept", "stale_request", 409,
                                   current=[c["request_id"] for c in cur])
            if p["project_id"] != pid or (p["task_id"] and p["task_id"] != tid):
                raise ControlError("request belongs to another task", "wrong_target", 409)
            if sid and p["session_id"] != sid:
                raise ControlError("request belongs to another session", "wrong_target", 409)
            sid = p["session_id"]
            if kind == "answer_question":
                qs = (_uj(p["data"], {}) or {}).get("questions") or []
                ans = body.get("answers")
                if not isinstance(ans, list) or (qs and len(ans) != len(qs)) or not all(
                        isinstance(a, list) and a and all(isinstance(x, str) for x in a) for a in ans):
                    raise ControlError(f"answers must be one list of strings per question "
                                       f"({len(qs) or 1} expected)")
                if sum(len(x) for a in ans for x in a) > st["max_instruction_chars"]:
                    raise ControlError(f"answer is over {st['max_instruction_chars']} characters")
                payload = {"answers": ans}
            else:
                reply = body.get("reply")
                if reply not in PERMISSION_REPLIES:
                    raise ControlError("reply must be 'once' or 'reject' (persistent 'always' rules "
                                       "are not created from the control center)")
                payload = {"reply": reply, "message": _s(body.get("message"), 2000)}
            expected.update(request_id=rid, session_id=sid)
        elif kind in ("approve_review", "reject_review"):
            ap = tdata.get("approval") or {}
            ak = body.get("approval_kind")
            if task["state"] != "AWAITING_HUMAN" or ak not in (ap.get("kinds") or []):
                raise ControlError(f"{tid} is not waiting for a {ak!r} approval", "stale_state", 409)
            rev = body.get("revision")
            arts = body.get("artifacts") or {}
            # artifacts are reported per approval kind: {kind: {path: sha256}}
            if rev != ap.get("revision") or arts != ((ap.get("artifacts") or {}).get(ak) or {}):
                raise ControlError("the revision or evidence artifacts changed since this decision "
                                   "card was opened; reopen it and review again",
                                   "stale_evidence", 409)
            payload = {"approval_kind": ak, "revision": rev, "artifacts": arts,
                       "note": _s(body.get("note"), 4000)}
            if kind == "reject_review":
                fs = [_s(f, 2000) for f in (body.get("findings") or []) if str(f).strip()][:20]
                if not fs:
                    raise ControlError("say what is wrong (findings) when rejecting")
                payload.update(findings=fs, mode="request_changes" if body.get("mode") ==
                               "request_changes" else "reject")
            expected.update(revision=rev, artifacts_hash=_hash(arts))
        elif kind in ("pause", "cancel"):
            reason = _s(body.get("reason"), 500).strip()
            if not reason:
                raise ControlError("a reason is required")
            if kind == "cancel" and body.get("confirm") != f"cancel {tid}":
                raise ControlError(f"type 'cancel {tid}' to confirm cancelling for good")
            if task["state"] in ("COMPLETE", "CANCELLED"):
                raise ControlError(f"{tid} is {task['state']}", "stale_state", 409)
            payload = {"reason": reason, **({"via": "chat"} if body.get("chat") else {})}
        elif kind == "resume":
            if task["state"] != "PAUSED":
                raise ControlError(f"{tid} is {task['state']}, not PAUSED", "stale_state", 409)
        elif kind == "unblock":
            if task["state"] not in ("BLOCKED", "FAILED"):
                raise ControlError(f"{tid} is {task['state']}, not BLOCKED/FAILED", "stale_state", 409)
            res = _s(body.get("resolution"), 1000).strip()
            if not res:
                raise ControlError("say what was fixed (resolution)")
            payload = {"resolution": res, "reset_attempts": bool(body.get("reset_attempts")),
                       **({"via": "chat"} if body.get("chat") else {})}
        elif kind == "instruction":
            text = str(body.get("text") or "")
            if not text.strip():
                raise ControlError("instruction text is empty")
            if len(text) > st["max_instruction_chars"]:
                raise ControlError(f"instruction is over {st['max_instruction_chars']} characters")
            delivery = body.get("delivery") or "next_session"
            if delivery not in ("next_session", "pause_and_steer"):
                raise ControlError("delivery must be next_session or pause_and_steer")
            scope = body.get("scope") or "task"
            if scope not in ("task", "session"):
                raise ControlError("scope must be task or session")
            if delivery == "pause_and_steer" and task["state"] not in ("IMPLEMENTING", "CLOSING"):
                raise ControlError(f"pause-and-steer needs a running worker; {tid} is "
                                   f"{task['state']} (queue it for the next session instead)",
                                   "stale_state", 409)
            if scope == "session" and delivery != "pause_and_steer":
                raise ControlError("a session-specific instruction can only be delivered by "
                                   "pause-and-steer to that session")
            if scope == "session" and sid != tdata.get("session_id"):
                raise ControlError("that session is no longer the task's active session",
                                   "stale_session", 409)
            payload = {"text": text, "delivery": delivery, "scope": scope}
            expected.update(session_id=sid if scope == "session" or delivery == "pause_and_steer"
                            else "")
        elif kind == "build_rerun":
            # build replay R4: bound to a journal run of THIS task; the coordinator checks
            # the setting, the commit and the slot again before running anything
            rid = _s(body.get("run_id"), 120)
            run = self.db.query_one("SELECT run_id FROM cc_build_runs WHERE run_id=? AND "
                                    "project_id=? AND task_id=?", (rid, pid, tid)) if rid else None
            if not run:
                raise ControlError(f"no build run {rid!r} reported for {tid}", "unknown_run", 404)
            payload = {"run_id": rid, "slot": _s(body.get("slot"), 64)}
            expected.pop("task_state", None)
        elif kind == "lanes":
            # operational: pause/un-pause proactive helper lanes for the project
            # (never enables a lane the profile has off)
            payload = {"paused": bool(body.get("paused", True)), "note": _s(body.get("note"), 500)}
            expected.pop("task_state", None)
        elif kind == "decision_answer":
            # authority is the operator, always: the signed-in session supplies the
            # actor; a body claiming any other authority (a policy, a model) is refused
            if scopes is not None and not {"operator", "admin"} & set(scopes or []):
                raise ControlError("answering a decision needs an operator session", "forbidden", 403)
            if body.get("authority") not in (None, "", DECISION_AUTHORITY):
                raise ControlError("decisions are answered here with operator authority only",
                                   "authority_not_operator", 403)
            did = _s(body.get("decision_id"), 120)
            dec = next((x for x in (tdata.get("decisions") or []) if isinstance(x, dict)
                        and x.get("decision_id") == did), None) if did else None
            if not dec:
                raise ControlError(f"no decision {did!r} reported for {tid}", "unknown_decision", 404)
            again = dec.get("kind") == "commit_owner" and dec.get("status") == "answered"
            if dec.get("status") != "open" and not again:    # (the owner may change whose commit it is)
                raise ControlError(f"decision {did} is {dec.get('status')}, not open",
                                   "stale_decision", 409, current=dec.get("status"))
            # bound to the question the operator was shown: the page sends the
            # hash it rendered (task_view decisions carry it); none, or another
            # one, is refused, never filled in here
            qh = _hash(dec.get("question") or "")
            if not body.get("question_hash"):
                raise ControlError("question_hash is required: answer from the rendered question",
                                   "question_hash_required", 400)
            if str(body["question_hash"]) != qh:
                raise ControlError("the question changed since you opened it; read it again",
                                   "stale_decision", 409, current_hash=qh)
            option = _s(body.get("option"), 300)
            opts = [str(x) for x in (dec.get("options") or [])]
            if option and opts and option not in opts:
                raise ControlError("option is not one of the decision's options")
            answer = str(body.get("answer") or "").strip()
            if not answer and not option:
                raise ControlError("choose an option or write an answer")
            if len(answer) > st["max_instruction_chars"]:
                raise ControlError(f"answer is over {st['max_instruction_chars']} characters")
            if self.db.query_one("SELECT action_id FROM cc_actions WHERE project_id=? AND task_id=? "
                                 "AND kind='decision_answer' AND status IN ('accepted','claimed',"
                                 "'queued','delivered','applied') AND json_extract(payload, "
                                 "'$.decision_id')=?", (pid, tid, did)):
                raise ControlError("an answer to this decision is already in progress or applied",
                                   "duplicate_answer", 409)
            payload = {"decision_id": did, "decision_kind": _s(dec.get("kind"), 60),
                       "answer": answer, "option": option, "note": _s(body.get("note"), 2000),
                       "authority": DECISION_AUTHORITY, "actor": actor, "question_hash": qh,
                       "revision": _s(body.get("revision") or tdata.get("head_sha"), 64),
                       **({"via": "chat"} if body.get("chat") else {})}
            expected.update(decision_id=did, decision_status=dec["status"], question_hash=qh)
        elif kind in LEAD_ACTIONS:
            payload = self._lead_payload(kind, body, tdata, scopes, tid)
            expected = {"case_id": payload["case_id"],
                        "case_state": _s((tdata.get("lead") or {}).get("state"), 30)}
        elif kind == "withdraw_instruction":
            target = _s(body.get("target_action_id"), 80)
            t = self.db.query_one("SELECT * FROM cc_actions WHERE action_id=? AND kind='instruction'",
                                  (target,))
            if not t or t["project_id"] != pid:
                raise ControlError("no such instruction", "not_found", 404)
            if t["status"] == "accepted":
                return self.cancel_action(target, actor, projects)
            if t["status"] != "queued":
                raise ControlError(f"instruction is {t['status']}; only a queued one can be withdrawn",
                                   "stale_state", 409)
            payload = {"target_action_id": target}
        if not self.rate_ok(actor):
            raise ControlError("too many control actions; wait a minute", "rate_limited", 429)
        now = self.clock()
        aid = f"act-{uuid.uuid4().hex[:16]}"
        summary = self._summary(kind, payload, tid)
        try:
            with self._tx() as c:
                if rid and self._rows(c, "SELECT action_id FROM cc_actions WHERE request_id=? AND "
                                         "status IN ('accepted','claimed','queued','delivered',"
                                         "'applied')", (rid,)):
                    raise ControlError("another reply to this request is already in progress or "
                                       "delivered (another tab?)", "duplicate_reply", 409)
                # (asked above too: two answers that came at the same moment both passed there)
                if kind == "decision_answer" and self._rows(
                        c, "SELECT action_id FROM cc_actions WHERE project_id=? AND task_id=? AND "
                           "kind='decision_answer' AND status IN ('accepted','claimed','queued',"
                           "'delivered','applied') AND json_extract(payload, '$.decision_id')=?",
                        (pid, tid, payload["decision_id"])):
                    raise ControlError("an answer to this decision is already in progress or applied",
                                       "duplicate_answer", 409)
                seq = self._feed(c, "action", pid, sid, aid)
                c.execute("INSERT INTO cc_actions (action_id, idem_key, actor, kind, project_id, "
                          "task_id, run_id, session_id, request_id, payload, summary, expected, "
                          "status, status_detail, created_ts, expires_ts, updated_ts, seq) VALUES "
                          "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          (aid, idem, actor, kind, pid, tid, _s(tdata.get("run_id"), 120), sid, rid,
                           _j(payload), summary, _j(expected), "accepted",
                           "stored by Foundry; waiting for the coordinator to claim it", now,
                           now + st["action_ttl_s"], now, seq))
                c.execute("INSERT INTO cc_action_log (action_id, ts, status, actor, detail) VALUES "
                          "(?,?,?,?,?)", (aid, now, "accepted", actor, summary))
                if kind == "unblock" or kind in LEAD_ACTIONS:
                    # the task's derived recovery view changes with this action
                    self._feed(c, "task", pid, "", f"{pid}/{tid}")
        except Exception as e:                                   # noqa: BLE001
            if "UNIQUE" in str(e) and "request" in str(e):
                raise ControlError("another reply to this request is already in progress",
                                   "duplicate_reply", 409) from None
            if "UNIQUE" in str(e) and "idem" in str(e):
                ex = self.db.query_one("SELECT action_id FROM cc_actions WHERE idem_key=?", (idem,))
                return {**self.action_view(ex["action_id"]), "duplicate": True}
            raise
        self._notify()
        return self.action_view(aid)

    @staticmethod
    def _lead_payload(kind: str, body: dict, tdata: dict, scopes, tid: str) -> dict:
        """Check a lead case action against the case the bridge reported for
        this task: operator sessions only, the task's own case (project
        isolation is create_action's project check), still active."""
        if scopes is not None and not {"operator", "admin"} & set(scopes or []):
            raise ControlError("lead recovery controls need an operator session", "forbidden", 403)
        cid = _s(body.get("case_id"), 120)
        if not cid:
            raise ControlError("case_id is required")
        lead = tdata.get("lead") if isinstance(tdata.get("lead"), dict) else None
        if not lead or _s(lead.get("case_id"), 120) != cid:
            raise ControlError(f"no recovery case {cid!r} reported for {tid}", "unknown_case", 404,
                               current=_s((lead or {}).get("case_id"), 120))
        st = _s(lead.get("state"), 30)
        if st in LEAD_TERMINAL:
            raise ControlError(f"case {cid} is {st}", "stale_case", 409, current=st)
        exp = (body.get("expected") or {}).get("case_state")
        if exp and exp != st:
            raise ControlError(f"case {cid} is now {st} (you saw {exp}); review it first",
                               "stale_case", 409, current=st)
        note = str(body.get("note") or "")
        if len(note) > MAX_LEAD_NOTE:
            raise ControlError(f"note is over {MAX_LEAD_NOTE} characters")
        if kind == "lead_case_instruct" and not note.strip():
            raise ControlError("write the instruction (note)")
        if kind == "lead_case_pause" and lead.get("paused") is True:
            raise ControlError(f"case {cid} is already paused", "duplicate", 409)
        if kind == "lead_case_resume" and lead.get("paused") is not True:
            raise ControlError(f"case {cid} is not paused", "not_paused", 409)
        return {"case_id": cid, "note": note}

    def _project_pause_state(self, c, pid: str) -> tuple[Optional[dict], Optional[dict]]:
        """(the latest live-or-applied project_pause/resume action, the reported
        status) for one project."""
        last = self._rows(c, "SELECT action_id, kind, status, created_ts, updated_ts FROM "
                             "cc_actions WHERE project_id=? AND "
                             "kind IN ('project_pause','project_resume') AND status IN ('accepted',"
                             "'claimed','queued','delivered','applied') ORDER BY created_ts DESC, "
                             "rowid DESC LIMIT 1", (pid,))
        st = self._rows(c, "SELECT data, received_ts FROM cc_project_status WHERE project_id=?",
                        (pid,))
        status = _uj(st[0]["data"], {}) if st else None
        if last and last[0]["status"] == "applied" and isinstance((status or {}).get("paused"),
                                                                  bool) \
                and float(st[0]["received_ts"] or 0) > float(last[0]["updated_ts"] or 0):
            # v0.181.372: the coordinator reported after it had applied that action, so its word
            # is the newer one. A project resumed on the workstation (the CLI, the assistant)
            # stayed "already paused" here, and the page could neither pause nor resume it
            last = []
        return (last[0] if last else None), status

    def _create_assistant_action(self, actor: str, projects: list, body: dict, scopes,
                                 kind: str, idem: str, pid: str) -> dict:
        if scopes is not None and not {"operator", "admin"} & set(scopes or []):
            raise ControlError("the launch assistant needs an operator session", "forbidden", 403)
        if not pid:
            raise ControlError("project_id is required")
        if projects and pid not in projects:
            raise ControlError("this operator may not act on that project", "forbidden", 403)
        if kind == "assistant_plan":
            text = str(body.get("text") or "").strip()
            if not text:
                raise ControlError("say what you want done")
            if len(text) > MAX_ASSISTANT_TEXT:
                raise ControlError(f"request is over {MAX_ASSISTANT_TEXT} characters")
            payload = {"text": text}
            summary = f"launch assistant: plan for {pid} ({len(text)} chars)"
        else:
            plan_id = str(body.get("plan_id") or "")
            if not re.fullmatch(r"asp-[0-9a-f]{12}", plan_id):
                raise ControlError("plan_id is required (from the assistant's plan)")
            steps = body.get("steps")
            if steps is not None and (not isinstance(steps, list) or not all(
                    isinstance(i, int) and 0 <= i < 50 for i in steps)):
                raise ControlError("steps must be a list of step indexes")
            payload = {"plan_id": plan_id, "steps": steps}
            summary = f"launch assistant: run {plan_id} on {pid}"
        if not self.rate_ok(actor):
            raise ControlError("too many control actions; wait a minute", "rate_limited", 429)
        st = self.settings()
        now = self.clock()
        aid = f"act-{uuid.uuid4().hex[:16]}"
        try:
            with self._tx() as c:
                seq = self._feed(c, "action", pid, "", aid)
                c.execute("INSERT INTO cc_actions (action_id, idem_key, actor, kind, project_id, "
                          "task_id, run_id, session_id, request_id, payload, summary, expected, "
                          "status, status_detail, created_ts, expires_ts, updated_ts, seq) VALUES "
                          "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          (aid, idem, actor, kind, pid, "", "", "", "", _j(payload), summary,
                           _j({}), "accepted",
                           "stored by Foundry; waiting for the coordinator to claim it", now,
                           now + st["action_ttl_s"], now, seq))
                c.execute("INSERT INTO cc_action_log (action_id, ts, status, actor, detail) "
                          "VALUES (?,?,?,?,?)", (aid, now, "accepted", actor, summary))
        except Exception as e:                                   # noqa: BLE001
            if "UNIQUE" in str(e) and "idem" in str(e):
                ex = self.db.query_one("SELECT action_id FROM cc_actions WHERE idem_key=?", (idem,))
                return {**self.action_view(ex["action_id"]), "duplicate": True}
            raise
        self._notify()
        return self.action_view(aid)

    @staticmethod
    def _track_payload(kind: str, body: dict) -> tuple[dict, str]:
        """(payload, summary) of a track action, validated; ControlError otherwise."""
        name = _s(body.get("name"), 40).strip().lower()
        if kind in ("track_stop", "track_merge", *TRACK_LANE_ACTIONS) or (
                kind == "track_start" and not body.get("plan_id")):
            if not TRACK_NAME_RE.match(name):
                raise ControlError("name: 1-40 characters of a-z, 0-9, '.', '_' or '-'")

        def slot_of(v, what: str = "slot", unbind: bool = False) -> str:
            """A Studio slot id ('' = none); `unbind` also takes 'none' / '-' (= '')."""
            if v is None or v == "":
                return ""
            if not isinstance(v, str):
                raise ControlError(f"{what}: a slot id such as slot-2")
            v = v.strip()
            if unbind and v.lower() in ("none", "-", "here"):
                return ""
            if not TRACK_SLOT_RE.match(v):
                raise ControlError(f"{what}: a slot id such as slot-2 (letters, digits, _ and -)")
            return v
        if kind == "track_bring_home":
            fl = body.get("force_local", False)
            if not isinstance(fl, bool):
                raise ControlError("force_local must be true or false")
            p = {"name": name}
            if fl:
                p["force_local"] = True
            return p, (f"bring lane {name} home from the last commit fetched (its slot is away)"
                       if fl else f"bring lane {name} home")
        if kind == "track_set_slot":
            if "slot" not in body:
                raise ControlError("slot: a slot id, or \"none\" to unbind the track")
            slot = slot_of(body.get("slot"), unbind=True)
            return {"name": name, "slot": slot or "none"}, (
                f"move track {name} to {slot}" if slot else f"unbind track {name} from its slot")
        if kind == "tracks_analyze":
            return {}, "analyze the sprint plans for parallel tracks"
        if kind == "track_status":
            return {}, "track status"
        if kind == "tracks_propose":
            n = body.get("max_agents")
            if n is not None and (isinstance(n, bool) or not isinstance(n, int)
                                  or not 1 <= n <= MAX_AGENTS_LIMIT):
                raise ControlError(f"max_agents must be a whole number 1..{MAX_AGENTS_LIMIT}")
            return ({"max_agents": n} if n is not None else {},
                    "propose tracks" + (f" for {n} agents" if n else ""))
        if kind == "set_max_agents":
            n = body.get("max_agents")
            if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= MAX_AGENTS_LIMIT:
                raise ControlError(f"max_agents must be a whole number 1..{MAX_AGENTS_LIMIT}")
            return {"max_agents": n}, f"set max_agents to {n}"
        if kind == "track_start":
            plan_id = _s(body.get("plan_id"), 40)
            if plan_id:
                if not TRACK_PLAN_RE.match(plan_id):
                    raise ControlError("plan_id must come from a tracks_propose result")
                names = body.get("names")
                if names is not None and (not isinstance(names, list) or any(
                        not isinstance(x, str) or not TRACK_NAME_RE.match(x) for x in names)):
                    raise ControlError("names must be a list of track names")
                p = {"plan_id": plan_id}
                if names:
                    p["names"] = names[:MAX_TRACK_SPRINTS]
                slots = body.get("slots")
                if slots is not None:
                    if not isinstance(slots, dict) or len(slots) > MAX_TRACK_SPRINTS or any(
                            not isinstance(k, str) or not TRACK_NAME_RE.match(k)
                            for k in slots):
                        raise ControlError("slots must map track names to slot ids")
                    slots = {k: slot_of(v, f"slots.{k}") for k, v in slots.items()}
                    used = [v for v in slots.values() if v]
                    if len(used) != len(set(used)):
                        raise ControlError("slots: one track per slot")
                    if used:
                        p["slots"] = {k: v for k, v in slots.items() if v}
                on = ", ".join(f"{k} on {v}" for k, v in (p.get("slots") or {}).items())
                return p, f"start the tracks of proposal {plan_id}" + (
                    f" ({', '.join(names)})" if names else "") + (f"; {on}" if on else "")
            sprints = body.get("sprints")
            if not isinstance(sprints, list) or not sprints or len(sprints) > MAX_TRACK_SPRINTS \
                    or any(not isinstance(x, str) or not x.strip() for x in sprints):
                raise ControlError(f"sprints must be 1..{MAX_TRACK_SPRINTS} sprint ids")
            p = {"name": name, "sprints": [_s(x, 120) for x in sprints]}
            needs = body.get("needs")
            if needs is not None:
                if not isinstance(needs, list) or any(not isinstance(x, str) for x in needs):
                    raise ControlError("needs must be a list of strings")
                p["needs"] = [_s(x, 20) for x in needs][:8]
            slot = slot_of(body.get("slot"))
            if slot:
                p["slot"] = slot
            return p, f"start track {name}: {' -> '.join(p['sprints'])}" + (
                f" on {slot}" if slot else "")
        if kind == "track_stop":
            reason = _s(body.get("reason"), 500)
            return {"name": name, "reason": reason, **({"via": "chat"} if body.get("chat") else {})}, f"stop track {name}" + (
                f": {reason}" if reason else "")
        option = _s(body.get("option"), 60)
        p = {"name": name}
        if option:
            p["option"] = option
        return p, (f"track {name}: {option}" if option else f"merge track {name}")

    def _create_track_action(self, actor: str, projects: list, body: dict, scopes, kind: str,
                             idem: str, pid: str) -> dict:
        if scopes is not None and not {"operator", "admin"} & set(scopes or []):
            raise ControlError("track actions need an operator session", "forbidden", 403)
        if not pid:
            raise ControlError("project_id is required")
        if projects and pid not in projects:
            raise ControlError("this operator may not act on that project", "forbidden", 403)
        payload, summary = self._track_payload(kind, body)
        chat = body.get("chat")
        if isinstance(chat, dict):
            payload["chat"] = {k: _s(chat.get(k), 80) for k in ("thread", "turn", "call")}
        if not self.rate_ok(actor):
            raise ControlError("too many control actions; wait a minute", "rate_limited", 429)
        st = self.settings()
        now = self.clock()
        aid = f"act-{uuid.uuid4().hex[:16]}"
        try:
            with self._tx() as c:
                seq = self._feed(c, "action", pid, "", aid)
                c.execute("INSERT INTO cc_actions (action_id, idem_key, actor, kind, project_id, "
                          "task_id, run_id, session_id, request_id, payload, summary, expected, "
                          "status, status_detail, created_ts, expires_ts, updated_ts, seq) VALUES "
                          "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          (aid, idem, actor, kind, pid, "", "", "", "", _j(payload), summary,
                           _j({}), "accepted",
                           "stored by Foundry; waiting for the coordinator to claim it", now,
                           now + st["action_ttl_s"], now, seq))
                c.execute("INSERT INTO cc_action_log (action_id, ts, status, actor, detail) "
                          "VALUES (?,?,?,?,?)", (aid, now, "accepted", actor, summary))
        except Exception as e:                                   # noqa: BLE001
            if "UNIQUE" in str(e) and "idem" in str(e):
                ex = self.db.query_one("SELECT action_id FROM cc_actions WHERE idem_key=?", (idem,))
                return {**self.action_view(ex["action_id"]), "duplicate": True}
            raise
        self._notify()
        return self.action_view(aid)

    @staticmethod
    def _prep_payload(kind: str, body: dict) -> dict:
        """The validated payload of a prep_* action (the coordinator checks again:
        files, task ids, after-action syntax); ControlError otherwise."""
        if kind == "prep_run_now" or kind in KIT_ACTIONS or kind in CARE_ACTIONS:
            return {}
        if kind in EXAMPLE_ACTIONS:
            card = _s(body.get("card"), 160).strip()
            if not card or not isinstance(body.get("hidden"), bool):
                raise ControlError("card (the sprint shown as an example) and hidden (true or false) are required")
            return {"card": card, "hidden": body["hidden"]}
        if kind in GRADE_ACTIONS:
            op = _s(body.get("op"), 10)
            if op not in GRADE_OPS:
                raise ControlError(f"op must be one of {', '.join(GRADE_OPS)}")
            return {"op": op}
        if kind in FIXED_ACTIONS:
            op = _s(body.get("op"), 10)
            if op not in FIXED_OPS:
                raise ControlError(f"op must be one of {', '.join(FIXED_OPS)}")
            if op == "task":
                key, state = _s(body.get("key"), 40), _s(body.get("state"), 5)
                if not key or state not in ("on", "off"):
                    raise ControlError("key and state (on or off) are required")
                return {"op": op, "key": key, "state": state}
            if op != "start":
                return {"op": op}
            what = _s(body.get("what"), 10)
            if what not in ("itself", "examples", "checks"):
                raise ControlError("what must be itself, examples or checks")
            return {"op": op, "what": what, "persona": _s(body.get("persona"), 120).strip()}
        if kind in REPLAY_ACTIONS:
            op = _s(body.get("op"), 10)
            if op not in REPLAY_OPS:
                raise ControlError(f"op must be one of {', '.join(REPLAY_OPS)}")
            if op == "case":
                return {"op": op, "case_id": _s(body.get("case_id"), 40), "state": _s(body.get("state"), 5)}
            if op == "label":            # the owner's answer to the judge's question about one agreed list
                n, label = body.get("n"), _s(body.get("label"), 5)
                if isinstance(n, bool) or not isinstance(n, int) or not 0 <= n < 100 or label not in ("yes", "no"):
                    raise ControlError("label must be yes or no, for the list n of a case")
                return {"op": op, "run_id": _s(body.get("run_id"), 40), "case_id": _s(body.get("case_id"), 40),
                        "n": n, "label": label}
            if op != "start":
                return {"op": op}
            sides = {}
            for k in ("now", "new"):
                v = body.get(k)
                if not isinstance(v, dict):
                    raise ControlError(f"{k} must be {{persona, rules}}")
                sides[k] = {"persona": _s(v.get("persona"), 120).strip(), "rules": _s(v.get("rules"), 10) or "full"}
            if _s(body.get("mode"), 10) == "checks":             # who judges the agreed lists; empty: the project's own
                sides["new"]["judge"] = _s(body["new"].get("judge"), 120).strip()
            return {"op": op, "mode": _s(body.get("mode"), 10), **sides}
        if kind in ("prep_remove", "prep_reorder"):
            eid = _s(body.get("id"), 20)
            if not PREP_ID_RE.match(eid):
                raise ControlError("id must be a prep entry id (pq-…)")
            if kind == "prep_remove":
                return {"id": eid}
            pos = body.get("position")
            if isinstance(pos, bool) or not isinstance(pos, int) or not 1 <= pos <= 1000:
                raise ControlError("position must be a whole number 1..1000")
            return {"id": eid, "position": pos}
        ek = _s(body.get("entry_kind") or body.get("kind_of_entry") or "patch", 10)
        if ek not in PREP_KINDS_OF_ENTRY:
            raise ControlError(f"entry_kind must be one of {', '.join(PREP_KINDS_OF_ENTRY)}")
        msg = " ".join(str(body.get("message") or "").split())
        if not msg or len(msg) > 300:
            raise ControlError("message: the commit subject, 1-300 characters")
        out: dict = {"kind": ek, "message": msg}
        for k, cap in (("source", 1000), ("command", 2000), ("after_task", 80),
                       ("after_state", 20)):
            v = str(body.get(k) or "").strip()
            if len(v) > cap:
                raise ControlError(f"{k} is over {cap} characters")
            if v:
                out[k] = v
        bd = str(body.get("body") or "").strip()
        if len(bd) > MAX_PREP_TEXT:
            raise ControlError(f"body is over {MAX_PREP_TEXT} characters")
        if bd:
            out["body"] = bd
        pt = str(body.get("patch_text") or "")
        if len(pt) > MAX_PREP_PATCH:
            raise ControlError("patch_text is over 2 MB; queue a patch file path instead")
        if pt.strip():
            out["patch_text"] = pt
        for k in ("after_actions", "hold_tasks", "paths"):
            v = body.get(k)
            if v in (None, ""):
                continue
            if not isinstance(v, list) or len(v) > 40 or any(
                    not isinstance(x, str) or not x.strip() or len(x) > 2000 for x in v):
                raise ControlError(f"{k} must be a list of up to 40 non-empty strings")
            out[k] = [x.strip() for x in v]
        for k in ("hold_minutes", "position"):
            v = body.get(k)
            if v in (None, "", 0):
                continue
            if isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= 100000:
                raise ControlError(f"{k} must be a positive whole number")
            out[k] = v
        if ek in ("patch", "branch") and not out.get("source") and not out.get("patch_text"):
            raise ControlError("a patch needs a file path (or pasted patch text); a branch "
                               "needs its name")
        if ek == "script" and not out.get("command"):
            raise ControlError("a script entry needs a command")
        return out

    def _create_prep_action(self, actor: str, projects: list, body: dict, scopes, kind: str,
                            idem: str, pid: str, limited: bool = False) -> dict:
        if scopes is not None and not {"operator", "admin"} & set(scopes or []):
            raise ControlError("repo changes need an operator session", "forbidden", 403)
        if not pid:
            raise ControlError("project_id is required")
        if projects and pid not in projects:
            raise ControlError("this operator may not act on that project", "forbidden", 403)
        payload = self._prep_payload(kind, body)
        # a session or key that is limited to projects, an admin's too: no command on the
        # coordinator's machine (v0.181.429)
        limited = limited or (kind == "prep_add" and bool(projects) and scopes is not None)
        why = user_action_problem(kind, payload) if limited else ""
        if why:
            raise ControlError(why, "admin_only", 403)
        if limited and kind == "prep_add":
            if not self.coordinator_online(pid, PREP_LIMITED_FEATURE):
                # an older one would land it without looking at its files
                raise ControlError(f"{pid}'s coordinator is not running, or is older than "
                                   "v0.181.368 and cannot check a user's repo change; start or "
                                   "update it", "no_prep_limited_feature", 409)
            payload["limited"] = True        # the coordinator refuses the same, and the files too
        if not self.rate_ok(actor):
            raise ControlError("too many control actions; wait a minute", "rate_limited", 429)
        st = self.settings()
        now = self.clock()
        aid = f"act-{uuid.uuid4().hex[:16]}"
        summary = self._summary(kind, payload, pid)
        stored = payload
        try:
            with self._tx() as c:
                seq = self._feed(c, "action", pid, "", aid)
                c.execute("INSERT INTO cc_actions (action_id, idem_key, actor, kind, project_id, "
                          "task_id, run_id, session_id, request_id, payload, summary, expected, "
                          "status, status_detail, created_ts, expires_ts, updated_ts, seq) VALUES "
                          "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          (aid, idem, actor, kind, pid, "", "", "", "", _j(stored), summary,
                           _j({}), "accepted",
                           "stored by Foundry; waiting for the coordinator to claim it", now,
                           now + st["action_ttl_s"], now, seq))
                c.execute("INSERT INTO cc_action_log (action_id, ts, status, actor, detail) "
                          "VALUES (?,?,?,?,?)", (aid, now, "accepted", actor, summary))
        except Exception as e:                                   # noqa: BLE001
            if "UNIQUE" in str(e) and "idem" in str(e):
                ex = self.db.query_one("SELECT action_id FROM cc_actions WHERE idem_key=?", (idem,))
                return {**self.action_view(ex["action_id"]), "duplicate": True}
            raise
        self._notify()
        return self.action_view(aid)

    @staticmethod
    def _order_payload(kind: str, body: dict) -> tuple[dict, str]:
        """(payload, summary) of a standing-order action, validated; ControlError otherwise.
        The coordinator checks again against its own state (the sprint exists, no such
        order is active, the router names a reset time)."""
        def whole(key, lo, hi, required=False):
            v = body.get(key)
            if v is None or v == "":
                if required:
                    raise ControlError(f"{key} is required")
                return None
            if isinstance(v, bool) or not isinstance(v, (int, float)) or int(v) != v \
                    or not lo <= int(v) <= hi:
                raise ControlError(f"{key} must be a whole number {lo}..{hi}")
            return int(v)
        note = _s(body.get("note"), 500)
        if kind == "order_cancel":
            oid = _s(body.get("order_id"), 20)
            if not ORDER_ID_RE.match(oid):
                raise ControlError("order_id must be a standing order's id (so-...)")
            why = _s(body.get("why"), 300)
            return ({"order_id": oid, **({"why": why} if why else {})},
                    f"cancel standing order {oid}" + (f": {why}" if why else ""))
        if kind == "extend_time":
            task = _s(body.get("task"), 120).strip()
            if not task:
                raise ControlError("task is required")
            minutes = whole("minutes", 1, MAX_ORDER_MINUTES, required=True)
            return ({"task": task, "minutes": minutes, **({"note": note} if note else {})},
                    f"{minutes} more minutes for {task}" + (f": {note}" if note else ""))
        # the request's `kind` is the action (order_add); the order's own kind is order_kind
        ok = _s(body.get("order_kind"), 30)
        if ok not in ORDER_KINDS:
            raise ControlError(f"order_kind must be one of {', '.join(ORDER_KINDS)}")
        p: dict = {"kind": ok}
        minutes = body.get("minutes")
        if minutes not in (None, ""):
            if isinstance(minutes, bool) or not isinstance(minutes, (int, float)) \
                    or not 1 <= float(minutes) <= MAX_ORDER_MINUTES:
                raise ControlError(f"minutes must be a number 1..{MAX_ORDER_MINUTES}")
            p["minutes"] = float(minutes)
        reset = _s(body.get("reset"), 40).strip().lower()
        if reset:
            if not ORDER_RESET_RE.match(reset):
                raise ControlError("reset: the backend whose usage window should reset "
                                   "(claude, gpt, or a backend's name)")
            p["reset"] = reset
        if "minutes" in p and "reset" in p:
            raise ControlError("give minutes or a reset, not both")
        if ok == "keep_going":
            task = _s(body.get("task"), 120).strip()
            if not task:
                raise ControlError("keep_going needs the sprint (task)")
            if "minutes" in p or "reset" in p:
                raise ControlError("keep_going ends when its sprint completes: no minutes or reset")
            p["task"] = task
            for key, lo, hi in (("gap_minutes", 5, 720), ("per_day", 1, 48)):
                v = whole(key, lo, hi)
                if v is not None:
                    p[key] = v
            what = f"keep {task} going until it completes"
        elif ok == "pause_all":
            if "minutes" not in p and "reset" not in p:
                raise ControlError("pause_all needs an end: minutes, or a backend whose usage "
                                   "window should reset")
            what = "pause all sprints " + (f"for {p['minutes']:g} min" if "minutes" in p
                                           else f"until the {reset} window resets")
        else:
            if "reset" in p:
                raise ControlError("claude_agents takes minutes or no end (until cancelled)")
            p["n"] = whole("n", 1, 32, required=True)
            what = (f"{p['n']} Claude agent{'s' if p['n'] != 1 else ''} only "
                    + (f"for {p['minutes']:g} min" if "minutes" in p else "until cancelled"))
        if note:
            p["note"] = note
        return p, f"standing order: {what}"

    def _create_order_action(self, actor: str, projects: list, body: dict, scopes, kind: str,
                             idem: str, pid: str, limited: bool = False) -> dict:
        if scopes is not None and not {"operator", "admin"} & set(scopes or []):
            raise ControlError("standing orders need an operator session", "forbidden", 403)
        if not pid:
            raise ControlError("project_id is required")
        if projects and pid not in projects:
            raise ControlError("this operator may not act on that project", "forbidden", 403)
        payload, summary = self._order_payload(kind, body)
        why = user_action_problem(kind, payload) if limited else ""
        if why:
            raise ControlError(why, "admin_only", 403)
        if not self.rate_ok(actor):
            raise ControlError("too many control actions; wait a minute", "rate_limited", 429)
        st = self.settings()
        now = self.clock()
        aid = f"act-{uuid.uuid4().hex[:16]}"
        tid = str(payload.get("task") or "")
        try:
            with self._tx() as c:
                seq = self._feed(c, "action", pid, "", aid)
                c.execute("INSERT INTO cc_actions (action_id, idem_key, actor, kind, project_id, "
                          "task_id, run_id, session_id, request_id, payload, summary, expected, "
                          "status, status_detail, created_ts, expires_ts, updated_ts, seq) VALUES "
                          "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          (aid, idem, actor, kind, pid, tid, "", "", "", _j(payload), summary,
                           _j({}), "accepted",
                           "stored by Foundry; waiting for the coordinator to claim it", now,
                           now + st["action_ttl_s"], now, seq))
                c.execute("INSERT INTO cc_action_log (action_id, ts, status, actor, detail) "
                          "VALUES (?,?,?,?,?)", (aid, now, "accepted", actor, summary))
        except Exception as e:                                   # noqa: BLE001
            if "UNIQUE" in str(e) and "idem" in str(e):
                ex = self.db.query_one("SELECT action_id FROM cc_actions WHERE idem_key=?", (idem,))
                return {**self.action_view(ex["action_id"]), "duplicate": True}
            raise
        self._notify()
        return self.action_view(aid)

    def _create_edits_action(self, actor: str, projects: list, body: dict, scopes, kind: str,
                             idem: str, pid: str) -> dict:
        """studio_edits_answer {id, choice, confirm}: the project's owner (a user's session
        on their own project) or an admin answers an item the coordinator reported."""
        if scopes is not None and not {"operator", "admin"} & set(scopes or []):
            raise ControlError("answering Studio hand edits needs an operator session",
                               "forbidden", 403)
        if not pid:
            raise ControlError("project_id is required")
        if projects and pid not in projects:
            raise ControlError("this operator may not act on that project", "forbidden", 403)
        iid = _s(body.get("id"), 20)
        if not re.fullmatch(r"[0-9a-f]{8}", iid):
            raise ControlError("id must be the item's 8-character id")
        choice = _s(body.get("choice"), 10)
        if choice not in EDITS_CHOICES:
            raise ControlError(f"choice must be one of {', '.join(EDITS_CHOICES)}")
        items = (self.studio_edits_view([pid] if projects else [], pid).get("studio_edits")
                 or {}).get(pid) or {}
        item = next((i for i in items.get("items") or [] if i.get("id") == iid), None)
        if item is None:
            raise ControlError(f"no open Studio hand-edit item {iid} reported for {pid}",
                               "unknown_item", 404)
        if item.get("state") != "open":
            raise ControlError(f"item {iid} is already {item.get('state')}", "conflict", 409)
        if choice == "merge" and item.get("kind") == "import":
            raise ControlError("a Studio import is approved (accept) or discarded",
                               "conflict", 409)
        if choice != "discard" and not item.get("based"):
            raise ControlError("Foundry cannot tell which commit these scripts were pushed "
                               "from, so only discard is offered (compare the branch by hand)",
                               "conflict", 409)
        confirm = body.get("confirm")
        if choice == "discard":
            if not isinstance(confirm, list) or len(confirm) > 50 or \
                    not all(isinstance(x, str) and len(x) <= 500 for x in confirm):
                raise ControlError("discard needs confirm: the list of the item's scripts")
            if sorted(confirm) != sorted(item.get("scripts") or []):
                raise ControlError("confirm must name exactly the item's scripts: "
                                   + ", ".join((item.get("scripts") or [])[:20]))
            confirm = [str(x) for x in confirm]
        else:
            confirm = None
        payload = {"id": iid, "choice": choice, "confirm": confirm}
        summary = self._summary(kind, payload, pid)
        if not self.rate_ok(actor):
            raise ControlError("too many control actions; wait a minute", "rate_limited", 429)
        st = self.settings()
        now = self.clock()
        aid = f"act-{uuid.uuid4().hex[:16]}"
        try:
            with self._tx() as c:
                seq = self._feed(c, "action", pid, "", aid)
                c.execute("INSERT INTO cc_actions (action_id, idem_key, actor, kind, project_id, "
                          "task_id, run_id, session_id, request_id, payload, summary, expected, "
                          "status, status_detail, created_ts, expires_ts, updated_ts, seq) VALUES "
                          "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          (aid, idem, actor, kind, pid, "", "", "", "", _j(payload), summary,
                           _j({}), "accepted",
                           "stored by Foundry; waiting for the coordinator to claim it", now,
                           now + st["action_ttl_s"], now, seq))
                c.execute("INSERT INTO cc_action_log (action_id, ts, status, actor, detail) "
                          "VALUES (?,?,?,?,?)", (aid, now, "accepted", actor, summary))
        except Exception as e:                                   # noqa: BLE001
            if "UNIQUE" in str(e) and "idem" in str(e):
                ex = self.db.query_one("SELECT action_id FROM cc_actions WHERE idem_key=?", (idem,))
                return {**self.action_view(ex["action_id"]), "duplicate": True}
            raise
        self._notify()
        return self.action_view(aid)

    def studio_edits_view(self, projects: list, project: str = "") -> dict:
        """The `studio_edits` block of the coordinator heartbeats, per project: the Studio
        hand edits the push left alone, waiting for the owner's answer (the Inbox)."""
        out, best, _by = self._coord_blocks(projects, "studio_edits")
        if projects:
            out = {k: v for k, v in out.items() if k in projects}
        if project:
            out = {k: v for k, v in out.items() if k == project}
        clean = {}
        for k, v in out.items():
            if not isinstance(v, dict):
                continue
            items = []
            for i in (v.get("items") or [])[:50]:
                if not isinstance(i, dict):
                    continue
                items.append({"id": _s(i.get("id"), 20), "branch": _s(i.get("branch"), 120),
                              "state": _s(i.get("state"), 20),
                              "kind": "import" if i.get("kind") == "import" else "edits",
                              "taken": _whole(i.get("taken")),
                              # v0.181.329: the Studio slot whose place holds it ('' = the
                              # workstation's own Studio)
                              "studio": _s(i.get("studio"), 64),
                              "based": i.get("based") is not False,
                              "created": _f(i.get("created")),
                              "scripts": [_s(x, 500) for x in (i.get("scripts") or [])[:50]
                                          if isinstance(x, str)],
                              "detail": _s(i.get("detail"), 300)})
            clean[k] = {"items": items, "error": _s(v.get("error"), 200)}
        return {"studio_edits": clean, "source": (best or {}).get("source_id"),
                "age_s": (round(self.clock() - (best.get("last_seen") or 0)) if best else None)}

    def game_facts(self, projects: list, project: str = "") -> dict:
        """The `games` block of the coordinator heartbeats, per Roblox project (v0.181.367):
        {place_notes: [text]}, what its settings and its game.toml say about its place ids, and
        `kit` (v0.181.371): the kit version its checkout is on, "" = not on the kit; left out
        when its coordinator does not say."""
        out, _best, _by = self._coord_blocks(projects, "games")
        clean = {}
        for k, v in out.items():
            if not isinstance(v, dict) or (projects and k not in projects) \
                    or (project and k != project):
                continue
            clean[k] = {"place_notes": [_s(x, 500) for x in (v.get("place_notes") or [])[:8]
                                        if isinstance(x, str)]}
            if isinstance(v.get("kit"), str):
                clean[k]["kit"] = _s(v["kit"], 40)
        return clean

    COORD_FRESH_S = 600                    # sources this far behind the freshest drop out

    def _coord_blocks(self, projects: list, key: str) -> tuple:
        """({project: block}, the source the page names, {project: {source, age_s}}).
        Admins' coordinators as before: the freshest one's block, plus the blocks of other
        admin coordinators heard within COORD_FRESH_S of it. A user's coordinator (its
        heartbeat marked user_key, already cut to that user's projects) gives its own
        projects' blocks where it is fresher, and never moves the cutoff or the named source
        (v0.181.322: a user's coordinator never blanks or hides the admin's projects)."""
        adm, usr = [], []
        for s in self.sources(projects):
            if s.get("kind") != "coordinator":
                continue
            d = s.get("detail") if isinstance(s.get("detail"), dict) else _uj(s.get("detail"), {})
            blk = (d or {}).get(key)
            if isinstance(blk, dict):
                (usr if (d or {}).get("user_key") else adm).append(
                    (float(s.get("last_seen") or 0), s, blk))
        out, by, best = {}, {}, None
        now = self.clock()

        seen: dict = {}

        def put(ts, s, blk):
            for k, v in blk.items():
                out[k] = v
                seen[k] = ts
                by[k] = {"source": s.get("source_id"), "age_s": round(now - ts)}
        if adm:
            adm.sort(key=lambda x: x[0])
            top = adm[-1][0]
            for ts, s, blk in adm:                # oldest first: fresher sources overwrite
                if ts >= top - self.COORD_FRESH_S and blk:
                    put(ts, s, blk)
                    best = s
            best = best or adm[-1][1]
        for ts, s, blk in sorted(usr, key=lambda x: x[0]):
            put(ts, s, {k: v for k, v in blk.items() if ts > seen.get(k, -1.0)})
            if not adm:
                best = s
        return out, best, by

    def test_sprints(self) -> dict:
        """{project: [sprint]}: what the fixed test tasks were cut from, as every coordinator said last
        (for the training data, which leaves them out)."""
        out: dict = {}
        for s in self.sources():
            d = s.get("detail") if isinstance(s.get("detail"), dict) else _uj(s.get("detail"), {})
            for pid, x in ((d or {}).get("fixed_tasks") or {}).items() if s.get("kind") == "coordinator" else ():
                if isinstance(x, dict) and isinstance(x.get("apart"), list):
                    out.setdefault(pid, set()).update(str(t) for t in x["apart"])
        return {k: sorted(v) for k, v in out.items()}

    def board_view(self, projects: list, project: str = "") -> dict:
        """The `board` block of the freshest coordinator heartbeat, per project (every
        seat, the stopped sprints, open decisions, done, orders, machine), plus what only
        the router knows: the models it served in its last 100 requests."""
        out, best, _by = self._coord_blocks(projects, "board")
        if projects:
            out = {k: v for k, v in out.items() if k in projects}
        if project:
            out = {k: v for k, v in out.items() if k == project}
        return {"board": out, "models": {} if projects else self.models_served(),
                "source": (best or {}).get("source_id"),
                "age_s": (round(self.clock() - (best.get("last_seen") or 0)) if best else None)}

    def quality_view(self, projects: list, project: str = "", admin: bool = False) -> dict:
        """The `quality` block of the coordinator heartbeats, per project: the measures of the
        newest finished sprints beside those of the sprints before them, and the models that
        served each role. {on: false} where the project keeps no quality records."""
        out, best, _by = self._coord_blocks(projects, "quality")
        fixed = self._coord_blocks([], "fixed_tasks")[0] if admin and not projects else {}
        rows = lambda x: x if isinstance(x, list) else []          # noqa: E731
        num = lambda v: (round(float(v), 2) if isinstance(v, (int, float))   # noqa: E731
                         and not isinstance(v, bool) and abs(v) < 1e15 else None)
        clean = {}
        for k, v in out.items():
            if not isinstance(v, dict) or (projects and k not in projects) \
                    or (project and k != project):
                continue
            ms = [{"key": _s(m.get("key"), 60), "label": _s(m.get("label"), 200),
                   "unit": _s(m.get("unit"), 12), "better": _s(m.get("better"), 10),
                   "error": _s(m.get("error"), 80),
                   **{n: num(m.get(n)) for n in ("value", "of", "before", "before_of")},
                   "parts": [{"label": _s(p.get("label"), 160), "n": num(p.get("n"))}
                             for p in rows(m.get("parts"))[:12] if isinstance(p, dict)]}
                  for m in rows(v.get("measures"))[:60] if isinstance(m, dict)]
            clean[k] = {"on": bool(v.get("on")), "error": _s(v.get("error"), 200),
                        "sprints": num(v.get("sprints")), "sprints_before": num(v.get("sprints_before")),
                        "measures": ms,
                        "flips": [{**{n: _s(m.get(n), 200) for n in ("row", "file", "owner", "state", "why")},
                                   **{n: num(m.get(n)) for n in ("times", "passes", "last_ts")},
                                   "tasks": [_s(x, 80) for x in rows(m.get("tasks"))[:6]]}
                                  for m in rows(v.get("flips"))[:40] if isinstance(m, dict)],
                        "models": [{"role": _s(m.get("role"), 60), "model": _s(m.get("model"), 160),
                                    **{n: num(m.get(n)) for n in (
                                        "sessions", "counted", "calls", "input", "output", "reasoning",
                                        "cache_read", "cache_write")}}
                                   for m in rows(v.get("models"))[:40] if isinstance(m, dict)],
                        "replay": self._replay_view(v.get("replay")),
                        **({"fixed": self._fixed_view(fixed[k])} if k in fixed else {}),
                        "broken_on": v.get("broken_on") is True,
                        "broken": [{**{n: _s(m.get(n), 200) for n in ("task", "path", "was", "now")},
                                    **{n: num(m.get(n)) for n in ("line", "ts")}}
                                   for m in rows(v.get("broken"))[:20] if isinstance(m, dict)],
                        "labels": self._labels_view(v.get("labels"))}
        return {"quality": clean, "source": (best or {}).get("source_id"),
                "age_s": (round(self.clock() - (best.get("last_seen") or 0)) if best else None)}

    def grades_view(self) -> dict:
        """Per project: how many sessions have which grade here, and the last pass over the
        finished sprints its coordinator reported (session_grades.status), typed and cut."""
        from . import training_quality
        obj = lambda x: x if isinstance(x, dict) else {}           # noqa: E731
        rows = lambda x: x if isinstance(x, list) else []          # noqa: E731
        num = lambda v: (round(float(v), 1) if isinstance(v, (int, float))   # noqa: E731
                         and not isinstance(v, bool) and abs(v) < 1e15 else 0)
        nums = lambda x, n: {_s(k, 80): num(v) for k, v in list(obj(x).items())[:n]}   # noqa: E731
        here = training_quality.grade_counts(self.db)
        out = {k: {"here": v, "online": False, "run": None} for k, v in here.items()}
        blocks, _best, by = self._coord_blocks([], "grades")
        online = {k for s in self.sources([]) if s.get("kind") == "coordinator" and s.get("fresh")
                  and GRADE_FEATURE in rows(obj(s.get("detail")).get("features"))
                  for k in rows(obj(s.get("detail")).get("projects")) if isinstance(k, str)}
        for k, v in self._coord_blocks([], "examples")[0].items():
            v = obj(v)                                 # work_cards.status: only where they are switched on
            out.setdefault(k, {"here": {}, "online": False, "run": None})["examples"] = {
                "mode": _s(v.get("mode"), 10), "why": _s(v.get("why"), 200),
                **{n: num(v.get(n)) for n in ("finished", "graded", "cards", "hidden", "sessions", "left")}}
        for k in {*blocks, *online}:
            r = obj(blocks.get(k))
            c = obj(r.get("counts"))
            out.setdefault(k, {"here": {}, "online": False, "run": None})
            out[k]["online"] = k in online
            if not r:
                continue
            out[k]["run"] = {
                **{n: _s(r.get(n), 300) for n in ("op", "state", "by", "waiting", "error")},
                **{n: num(r.get(n)) for n in ("done", "total", "started", "ended", "ts")},
                "age_s": (by.get(k) or {}).get("age_s"),
                "sprints": num(c.get("sprints")), "sessions": num(c.get("sessions")),
                "grades": nums(c.get("grades"), 8), "why": nums(c.get("why"), 30),
                "months": {_s(m, 7): nums(x, 4) for m, x in sorted(obj(c.get("months")).items())[-36:]},
                "dropped": [{**{n: _s(d.get(n), 160) for n in ("task_id", "session_id", "why")},
                             "commits": [_s(x, 12) for x in rows(d.get("commits"))[:6]]}
                            for d in rows(c.get("dropped"))[:60] if isinstance(d, dict)],
                "problems": [_s(p, 300) for p in rows(c.get("problems"))[:20]]}
        for k in self._coord_blocks([], "software")[0]:
            if k in out:
                out[k]["software"] = True      # not a game: the page says "project" there
        return out

    @staticmethod
    def _labels_view(r) -> dict:
        """How often the picture reviewer was right (picture_labels.status), typed."""
        r = r if isinstance(r, dict) else {}
        num = lambda v: int(v) if isinstance(v, (int, float)) and abs(v) < 1e9 else 0   # noqa: E731
        ms = r.get("models") if isinstance(r.get("models"), list) else []
        return {**{n: num(r.get(n)) for n in ("want", "asked", "answered")}, "models": [
            {"model": _s(m.get("model"), 160), "persona": _s(m.get("persona"), 160),
             **{n: num(m.get(n)) for n in ("passed", "passed_wrong", "faulted", "faulted_wrong")}}
            for m in ms[:20] if isinstance(m, dict)]}

    @staticmethod
    def _fixed_view(r) -> dict:
        """The fixed test tasks of a project (fixed_tasks.status) for an admin, every value cut and typed."""
        obj = lambda x: x if isinstance(x, dict) else {}           # noqa: E731
        rows = lambda x: [y for y in x if isinstance(y, dict)] if isinstance(x, list) else []   # noqa: E731
        num = lambda v: (round(float(v), 1) if isinstance(v, (int, float))   # noqa: E731
                         and not isinstance(v, bool) and abs(v) < 1e15 else None)
        two = lambda x: {k: num(obj(x).get(k)) for k in ("now", "new")}   # noqa: E731
        r = obj(r)

        def outcome(x) -> dict:
            return {**{k: num(x.get(k)) for k in ("of", "now", "new", "diff", "margin")}, "says": _s(x.get("says"), 20),
                    "text": _s(x.get("text"), 1200),
                    **{k: two(x.get(k)) for k in ("attempts", "minutes", "tokens", "interrupted", "void")},
                    "tasks": [{**{k: _s(t.get(k), 200) for k in ("key", "sprint", "title")},
                               **{k: num(t.get(k)) for k in ("now", "new", "now_of", "new_of")}}
                              for t in rows(x.get("tasks"))[:100]]}

        def live(x) -> dict:
            return {**{k: num(x.get(k)) for k in ("done", "of", "attempt", "pace", "hours")},
                    "wait": _s(x.get("wait"), 300), "task": _s(x.get("task"), 300),
                    **{k: two(x.get(k)) for k in ("interrupted", "void")}}
        return {"on": bool(r.get("on")), "able": r.get("able") is True, "error": _s(r.get("error"), 80),
                "persona": _s(r.get("persona"), 120), "note": _s(r.get("note"), 300), "waits": _s(r.get("waits"), 200),
                "compare": _s(r.get("compare"), 300),
                "cost": {"real": obj(r.get("cost")).get("real") is True,
                         **{k: num(obj(r.get("cost")).get(k)) for k in ("each", "tasks")},
                         "times": [{k: num(x.get(k)) for k in ("times", "hours")}
                                   for x in rows(obj(r.get("cost")).get("times"))[:5]]},
                "collecting": r.get("collecting") is True, "left": num(r.get("left")),
                "limits": {k: num(obj(r.get("limits")).get(k)) for k in ("count", "times", "minutes", "attempts")},
                "aside": [{"why": _s(x.get("why"), 300), "n": num(x.get("n"))} for x in rows(r.get("aside"))[:8]],
                "tasks": [{**{k: _s(x.get(k), 200) for k in ("key", "sprint", "kind", "title", "state")},
                           **{k: num(x.get(k)) for k in ("lines", "tests")}, "text": _s(x.get("text"), 8000)}
                          for x in rows(r.get("tasks"))[:200]],
                "runs": [{**{k: _s(x.get(k), 300) for k in ("run_id", "kind", "persona", "backend", "model", "state", "note",
                                                            "by_who")},
                          **{k: num(x.get(k)) for k in ("times", "minutes", "attempts", "tasks", "started", "ended")},
                          **({"result": outcome(obj(x.get("result")))} if x.get("state") == "done" else {}),
                          **({"live": live(obj(x.get("live")))} if isinstance(x.get("live"), dict) else {})}
                         for x in rows(r.get("runs"))[:10]]}

    @staticmethod
    def _replay_view(r) -> dict:
        """The replay set of a project (replayset.status), every value cut and typed."""
        r = r if isinstance(r, dict) else {}
        rows = lambda x: [y for y in x if isinstance(y, dict)] if isinstance(x, list) else []   # noqa: E731
        some = lambda x: x if isinstance(x, list) else []          # noqa: E731
        obj = lambda x: x if isinstance(x, dict) else {}           # noqa: E731
        num = lambda v: (round(float(v), 1) if isinstance(v, (int, float))   # noqa: E731
                         and not isinstance(v, bool) and abs(v) < 1e15 else None)
        side = lambda x: {**{k: _s(obj(x).get(k), 120) for k in ("persona", "rules")},   # noqa: E731
                          **({"checks": True, **{k: _s(obj(x).get(k), 120) for k in ("reader", "judge")}}
                             if obj(x).get("checks") is True else {})}
        flag = lambda v: v if isinstance(v, bool) else None       # noqa: E731

        def lists(x) -> dict:
            """Mode checks: the agreed lists and what the judge said of them."""
            x = obj(x)
            enough = x.get("enough") is True
            return {**{k: num(x.get(k)) for k in ("lists", "lines", "added", "tokens", "judge_tokens", "from_plan", "judged",
                                                  "of", "no_judge", "labelled", "need")}, "enough": enough,
                    # what the judge said of the lists comes only with the owner's labels
                    **({k: num(x.get(k)) for k in ("named", "margin", "agree")} if enough else {})}

        def sample(x) -> dict:
            """The judged lists the owner labels, as the judge was given them (40 checks of 400
            characters, 5 faults whole); what the judge said comes only with a label."""
            x = obj(x)
            who = lambda y: {**{k: _s(y.get(k), 200) for k in ("case_id", "task_id")}, "n": num(y.get("n"))}   # noqa: E731
            return {"left": num(x.get("left")),
                    "next": [{**who(y), "checks": [_s(c, 400) for c in some(y.get("checks"))[:40]],
                              "faults": [_s(f, 4000) for f in some(y.get("faults"))[:5]]} for y in rows(x.get("next"))[:4]],
                    "done": [{**who(y), "label": _s(y.get("label"), 3), "named": flag(y.get("named")),
                              "line": num(y.get("line")), "why": _s(y.get("why"), 400), "check": _s(y.get("check"), 400)}
                             for y in rows(x.get("done"))[:24] if y.get("label") in ("yes", "no")]}
        two = lambda x: {k: num(obj(x).get(k)) for k in ("now", "new")}   # noqa: E731
        part = lambda x: {k: num(obj(x).get(k)) for k in ("of", "now", "new", "diff", "margin")}   # noqa: E731

        def outcome(x) -> dict:
            x = obj(x)
            return {**part(x), "says": _s(x.get("says"), 40), "fault": part(x.get("fault")), "clean": part(x.get("clean")),
                    "errors": two(x.get("errors")), "tokens": two(x.get("tokens")), "each": two(x.get("each")),
                    **({"list": lists(x["list"])} if isinstance(x.get("list"), dict) else {}),
                    "models": {k: [_s(m, 120) for m in some(obj(x.get("models")).get(k))[:5]] for k in ("now", "new")},
                    "answers": [num(n) for n in some(x.get("answers"))[:2]]}
        return {"on": bool(r.get("on")), "error": _s(r.get("error"), 200),
                **{k: num(r.get(k)) for k in ("collecting", "left_out", "times")},
                "rules": [_s(x, 10) for x in some(r.get("rules"))[:4]],
                # what this coordinator can compare; one of before v0.181.381 says nothing: its two
                "modes": [_s(x, 10) for x in some(r.get("modes"))[:6]] or ["review", "build"],
                "personas": {k: _s(obj(r.get("personas")).get(k), 120) for k in ("reviewer", "implementer")},
                "cases": [{**{k: _s(x.get(k), 200) for k in ("case_id", "task_id", "kind", "title", "state")},
                           "sha": _s(x.get("sha"), 12), "chars": num(x.get("chars")),
                           "faults": [_s(f, 300) for f in some(x.get("faults"))[:3]]} for x in rows(r.get("cases"))[:100]],
                "runs": [{**{k: _s(x.get(k), 300) for k in ("run_id", "mode", "grader", "state", "note")},
                          **{k: num(x.get(k)) for k in ("times", "cases", "started", "ended")},
                          "now_side": side(x.get("now_side")), "new_side": side(x.get("new_side")),
                          "result": outcome(x.get("result")),
                          **({"sample": sample(x["sample"])} if isinstance(x.get("sample"), dict) else {})}
                         for x in rows(r.get("runs"))[:8]]}

    def models_served(self, limit: int = 100) -> dict:
        """{requests, served: {model: n}, fallbacks} over the last `limit` requests the
        router logged. A fallback is a request that needed more than one route."""
        try:
            read = getattr(self.db, "ro_query", None) or self.db.query
            rows = read("SELECT served_model, attempts, models_used FROM request_log ORDER BY id "
                        "DESC LIMIT ?", (max(1, min(1000, int(limit))),))
        except Exception:                                         # noqa: BLE001
            return {"requests": 0, "served": {}, "fallbacks": 0}
        served: dict = {}
        fell = 0
        for r in rows:
            m = _s(r.get("served_model"), 80) or "(none)"
            served[m] = served.get(m, 0) + 1
            mu = _uj(r.get("models_used"), []) or []
            try:
                if len(mu) > 1 or int(r.get("attempts") or 1) > 1:
                    fell += 1
            except (TypeError, ValueError):
                pass
        top = dict(sorted(served.items(), key=lambda kv: (-kv[1], kv[0]))[:12])
        return {"requests": len(rows), "served": top, "fallbacks": fell}

    def orders_view(self, projects: list, project: str = "") -> dict:
        """The `orders` block of the freshest coordinator heartbeat, per project
        ({active, ended, kinds}), and the watch log's last lines (the Orders tab)."""
        out, best, _by = self._coord_blocks(projects, "orders")
        log, seen = [], -1.0
        for s in self.sources(projects):        # the freshest admin coordinator's watch log
            if s.get("kind") != "coordinator":
                continue
            d = s.get("detail") if isinstance(s.get("detail"), dict) else _uj(s.get("detail"), {})
            wl = (d or {}).get("watch_log")
            if isinstance(wl, list) and not (d or {}).get("user_key") and \
                    float(s.get("last_seen") or 0) > seen:
                seen, log = float(s.get("last_seen") or 0), [_s(x, 500) for x in wl][-200:]
        if projects:
            out = {k: v for k, v in out.items() if k in projects}
        if project:
            out = {k: v for k, v in out.items() if k == project}
        return {"orders": out, "watch_log": [] if projects else log,
                "source": (best or {}).get("source_id"),
                "age_s": (round(self.clock() - (best.get("last_seen") or 0)) if best else None)}

    def prep_view(self, projects: list, project: str = "") -> dict:
        """The `prep_queue` block of the freshest coordinator heartbeat, per project
        (the Repo changes tab): {project: {enabled, settings, entries, state, last}}."""
        out, best, _by = self._coord_blocks(projects, "prep_queue")
        if projects:
            out = {k: v for k, v in out.items() if k in projects}
        if project:
            out = {k: v for k, v in out.items() if k == project}
        return {"prep_queue": out, "source": (best or {}).get("source_id"),
                "age_s": (round(self.clock() - (best.get("last_seen") or 0)) if best else None)}

    def tracks_view(self, projects: list, project: str = "") -> dict:
        """The `tracks` block of the freshest coordinator heartbeat, per project
        (the Tracks tab and the chat's track_status read it): {project: status},
        plus the source and its age. Empty when no coordinator reports tracks."""
        out, best, _by = self._coord_blocks(projects, "tracks")
        if projects:
            out = {k: v for k, v in out.items() if k in projects}
        if project:
            out = {k: v for k, v in out.items() if k == project}
        return {"tracks": out, "source": (best or {}).get("source_id"),
                "age_s": (round(self.clock() - (best.get("last_seen") or 0)) if best else None)}

    def queue_view(self, projects: list, project: str) -> dict:
        """One project's approved queue, from the `queue` field the bridge puts
        on task observations (position = priority; the coordinator owns the
        truth). The Automation page's Queue tab reads it: a 404 on the route is
        what used to keep approve/reorder/deps switched off (review A2)."""
        if not project:
            raise ControlError("project is required")
        if projects and project not in projects:
            raise ControlError("this operator may not read that project", "forbidden", 403)
        out = []
        for r in self.db.query("SELECT task_id, state, data FROM cc_tasks WHERE project_id=?",
                               (project,)):
            d = _uj(r["data"], {})
            q = d.get("queue") if isinstance(d.get("queue"), dict) else {}
            out.append({"task_id": r["task_id"], "state": r["state"],
                        "position": q.get("position"), "deps": q.get("deps") or [],
                        "approved_by": q.get("approved_by") or "",
                        "note": q.get("note") or d.get("next_action") or "",
                        "track": q.get("track") or ""})
        out.sort(key=lambda x: (x["position"] is None, x["position"] or 0, x["task_id"]))
        return {"tasks": out, "server_ts": self.clock()}

    # one-line "why you" for a Lead escalation: the case's reason code, said as
    # a sentence (review A3). Codes from foundry_coordinator/lead.py _escalate.
    _ESCALATION_SENTENCES = {
        "lead_permissions": "permission only you hold",
        "scope_core": "out of scope: touches a core contract",
        "external": "needs external input",
        "lead_asks": "the Lead asks you directly",
        "guard_violation": "a guard rule was violated",
        "served_model_mismatch": "the served model does not match the profile",
        "readiness": "a readiness check the Lead cannot clear",
        "repair_unavailable": "no repair path is available",
        "upgrade_missing": "the requested upgrade is not installed",
        "upgrade_rolled_back": "an upgrade was rolled back",
        "upgrade_failed": "an upgrade failed",
        "upgrade_cancelled": "an upgrade was cancelled",
        "answer_not_applicable": "your earlier answer no longer applies",
        "unknown_action": "the case asks for an action the Lead doesn't know",
    }

    @classmethod
    def _escalation_sentence(cls, code: str) -> str:
        code = (code or "").strip()
        if not code:
            return ""
        if code in cls._ESCALATION_SENTENCES:
            return cls._ESCALATION_SENTENCES[code]
        if code.startswith("max_") or code == "lead_hard_cap":
            return "recovery limits exhausted"
        return code.replace("_", " ")

    def decisions_inbox(self, projects: list) -> dict:
        """One "Your decisions" list across projects (review A3): every open
        decision — with the Lead's one-line escalation reason where there is
        one — plus the open operator questions, and how many decisions the
        Lead resolved itself in the last 7 days."""
        pf, pa = self._pfilter(projects)
        now = self.clock()
        week_ago = now - 7 * 86400
        live = {}
        for a in self.db.query("SELECT action_id, actor, status, payload, created_ts FROM "
                               "cc_actions WHERE kind='decision_answer' AND status IN "
                               "('accepted','claimed','queued','delivered','applied')" + pf, pa):
            did = (_uj(a.get("payload"), {}) or {}).get("decision_id")
            if did:
                live[did] = {"action_id": a["action_id"], "status": a["status"],
                             "by": a["actor"], "ts": a["created_ts"]}
        decisions, lead_7d = [], 0
        for t in self.db.query("SELECT project_id, task_id, state, data FROM cc_tasks "
                               "WHERE 1=1" + pf, pa):
            d = _uj(t["data"], {})
            decs = d.get("decisions") if isinstance(d.get("decisions"), list) else []
            lead = d.get("lead") if isinstance(d.get("lead"), dict) else {}
            for x in decs:
                if not isinstance(x, dict):
                    continue
                if x.get("status") != "open":
                    if (x.get("authority") == "lead_policy"
                            and (x.get("answered_ts") or 0) >= week_ago):
                        lead_7d += 1
                    continue
                if x.get("asks") == "lead":
                    continue                                 # the Lead answers it first
                row = {"project_id": t["project_id"], "task_id": t["task_id"],
                       "task_state": t["state"],
                       **{k: x.get(k) for k in ("decision_id", "kind", "question", "options",
                                                "recommendation", "recommended",
                                                "decision_class", "category",
                                                "timeout_minutes",
                                                "deadline_ts", "opened_ts")},
                       "question_hash": _hash(x.get("question") or "")}
                if x.get("decision_id") in live:
                    row["answer_action"] = live[x["decision_id"]]
                if x.get("kind") == "lead_escalation":
                    reason = str(x.get("escalation_reason") or "")
                    if not reason and lead.get("decision_id") == x.get("decision_id"):
                        # older coordinators: the case outcome is "needs_victor: <code>"
                        out = str(lead.get("outcome") or "")
                        reason = out.split(":", 1)[1].strip() if out.startswith(
                            "needs_victor") and ":" in out else ""
                    row["escalation_reason"] = self._escalation_sentence(reason)
                    row["lead"] = {k: lead.get(k) for k in ("case_id", "state",
                                                            "lead_session_id")}
                decisions.append(row)
        decisions.sort(key=lambda x: (x.get("deadline_ts") is None,
                                      x.get("deadline_ts") or 0,
                                      -(x.get("opened_ts") or 0)))
        questions = self.db.query("SELECT request_id, project_id, task_id, session_id, kind, "
                                  "created_ts FROM cc_pending WHERE status='open'" + pf, pa)
        return {"decisions": decisions, "questions": questions,
                "resolved_by_lead_7d": lead_7d, "server_ts": now}

    def client_sources(self) -> list[dict]:
        """Foundry Clients that heart-beat (kind client), freshest first."""
        return sorted([s for s in self.sources([]) if s["kind"] == "client"],
                      key=lambda s: -(s.get("last_seen") or 0))

    def _create_memory_action(self, actor: str, projects: list, body: dict, scopes, kind: str,
                              idem: str, pid: str) -> dict:
        """memory_add / memory_edit: project-scoped, operator sessions only. The
        body is checked here (file name, heading, text size); the coordinator
        validates again (secrets, the file's headings) and commits."""
        if scopes is not None and not {"operator", "admin"} & set(scopes or []):
            raise ControlError("editing project memory needs an operator session", "forbidden", 403)
        if not pid:
            raise ControlError("project_id is required")
        if projects and pid not in projects:
            raise ControlError("this operator may not act on that project", "forbidden", 403)
        file = _s(body.get("file"), 160).replace("\\", "/").strip().strip("/")
        if file.lower().startswith("docs/memory/"):
            file = file[len("docs/memory/"):]
        if kind in PLAYBOOK_ACTIONS:
            if not PLAYBOOK_FILE.match(file):
                raise ControlError("file must be templates/<name>.md, howto/<name>.md, "
                                   "fixes/<name>.md, scripts/<name>.md or formats/<name>.md")
        elif not MEMORY_FILE.match(file):
            raise ControlError("file must be DECISIONS.md, CONVENTIONS.md, ASSETS.md, KNOWN_ISSUES.md, "
                               "tracks/<name>.md or sprints/<ID>.md")
        heading = " ".join(str(body.get("heading") or "").split())
        if not heading:
            raise ControlError("a heading is required (the section the text goes under)")
        if len(heading) > MAX_MEMORY_HEADING or heading.startswith("#"):
            raise ControlError(f"heading must be one line of at most {MAX_MEMORY_HEADING} characters, "
                               "without '#'")
        text = str(body.get("text") or "")
        if not text.strip():
            raise ControlError("text is empty")
        if len(text) > MAX_MEMORY_TEXT:
            raise ControlError(f"text is over {MAX_MEMORY_TEXT} characters")
        payload = {"file": file, "heading": heading, "text": text}
        tid = _s(body.get("task_id"), 120)
        if tid:
            payload["task_id"] = tid
        chat = body.get("chat")
        if isinstance(chat, dict):
            payload["chat"] = {k: _s(chat.get(k), 80) for k in ("thread", "turn", "call")}
        if not self.rate_ok(actor):
            raise ControlError("too many control actions; wait a minute", "rate_limited", 429)
        st = self.settings()
        now = self.clock()
        aid = f"act-{uuid.uuid4().hex[:16]}"
        summary = self._summary(kind, payload, pid)
        try:
            with self._tx() as c:
                seq = self._feed(c, "action", pid, "", aid)
                c.execute("INSERT INTO cc_actions (action_id, idem_key, actor, kind, project_id, "
                          "task_id, run_id, session_id, request_id, payload, summary, expected, "
                          "status, status_detail, created_ts, expires_ts, updated_ts, seq) VALUES "
                          "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          (aid, idem, actor, kind, pid, "", "", "", "", _j(payload), summary,
                           _j({}), "accepted",
                           "stored by Foundry; waiting for the coordinator to claim it", now,
                           now + st["action_ttl_s"], now, seq))
                c.execute("INSERT INTO cc_action_log (action_id, ts, status, actor, detail) "
                          "VALUES (?,?,?,?,?)", (aid, now, "accepted", actor, summary))
        except Exception as e:                                   # noqa: BLE001
            if "UNIQUE" in str(e) and "idem" in str(e):
                ex = self.db.query_one("SELECT action_id FROM cc_actions WHERE idem_key=?", (idem,))
                return {**self.action_view(ex["action_id"]), "duplicate": True}
            raise
        self._notify()
        return self.action_view(aid)

    def _create_queue_action(self, actor: str, projects: list, body: dict, scopes, kind: str,
                             idem: str, pid: str, tid: str) -> dict:
        """queue_approve / queue_reorder / queue_deps / queue_requeue: edits of
        the coordinator's approved queue (review A2). Checked here against what
        the bridge last reported; the coordinator re-checks state, membership
        and cycles when it applies. queue_approve may name a task the bridge
        hasn't reported yet (a planned sprint), so it has no cc_tasks row or
        stale-state requirement."""
        if scopes is not None and not {"operator", "admin"} & set(scopes or []):
            raise ControlError("queue actions need an operator session", "forbidden", 403)
        if not pid or not tid:
            raise ControlError("project_id and task_id are required")
        if projects and pid not in projects:
            raise ControlError("this operator may not act on that project", "forbidden", 403)
        task = self.db.query_one("SELECT * FROM cc_tasks WHERE project_id=? AND task_id=?",
                                 (pid, tid))
        if not task and kind != "queue_approve":
            raise ControlError(f"{pid}/{tid} has not been reported by the coordinator bridge",
                               "unknown_task", 404)
        expected = dict(body.get("expected") or {})
        if task:
            expected.setdefault("task_state", task["state"])
            if expected["task_state"] != task["state"]:
                raise ControlError(f"{tid} is now {task['state']} (you saw "
                                   f"{expected['task_state']}); review the current state first",
                                   "stale_state", 409, current=task["state"])
        else:
            expected.pop("task_state", None)

        def _deps() -> list:
            deps = body.get("deps")
            if not isinstance(deps, list) or not all(isinstance(d, str) and d.strip()
                                                     for d in deps):
                raise ControlError("deps must be a list of task ids")
            deps = sorted({_s(d, 120).strip() for d in deps})
            if len(deps) > MAX_QUEUE_DEPS:
                raise ControlError(f"at most {MAX_QUEUE_DEPS} dependencies")
            if tid in deps:
                raise ControlError("a task can't depend on itself")
            return deps

        if kind == "queue_approve":
            if task and task["state"] != "QUEUED":
                raise ControlError(f"{tid} is {task['state']}; only a QUEUED task's approval "
                                   "(deps, note) can be updated", "stale_state", 409)
            payload = {"deps": _deps() if body.get("deps") is not None else [],
                       "note": _s(body.get("note"), MAX_QUEUE_NOTE),
                       "track": _s(body.get("track"), 80)}
            if not payload["track"]:
                payload.pop("track")
        elif kind == "queue_reorder":
            pos = body.get("position")
            if not isinstance(pos, int) or isinstance(pos, bool) or pos < 1:
                raise ControlError("position must be a whole number, 1 or higher")
            payload = {"position": pos}
        elif kind == "queue_deps":
            if task and task["state"] != "QUEUED":
                raise ControlError(f"{tid} is {task['state']}; dependencies can only change "
                                   "while QUEUED", "stale_state", 409)
            payload = {"deps": _deps()}
        else:                                                    # queue_requeue
            if task and task["state"] != "CANCELLED":
                raise ControlError(f"{tid} is {task['state']}; only a CANCELLED task is "
                                   "re-queued (passed work is never rerun)", "stale_state", 409)
            reason = _s(body.get("reason"), 500).strip()
            if not reason:
                raise ControlError("a reason is required")
            payload = {"reason": reason}
        if not self.rate_ok(actor):
            raise ControlError("too many control actions; wait a minute", "rate_limited", 429)
        st = self.settings()
        now = self.clock()
        aid = f"act-{uuid.uuid4().hex[:16]}"
        summary = self._summary(kind, payload, tid)
        dup = None
        try:
            with self._tx() as c:
                live = self._rows(c, "SELECT action_id FROM cc_actions WHERE project_id=? AND "
                                     "task_id=? AND kind IN (?,?,?,?) AND status IN "
                                     "('accepted','claimed','delivered','queued')",
                                  (pid, tid, *QUEUE_ACTIONS))
                if live:
                    dup = live[0]["action_id"]           # one queue action per task in flight
                else:
                    seq = self._feed(c, "action", pid, "", aid)
                    c.execute("INSERT INTO cc_actions (action_id, idem_key, actor, kind, "
                              "project_id, task_id, run_id, session_id, request_id, payload, "
                              "summary, expected, status, status_detail, created_ts, expires_ts, "
                              "updated_ts, seq) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                              (aid, idem, actor, kind, pid, tid, "", "", "", _j(payload), summary,
                               _j(expected), "accepted",
                               "stored by Foundry; waiting for the coordinator to claim it", now,
                               now + st["action_ttl_s"], now, seq))
                    c.execute("INSERT INTO cc_action_log (action_id, ts, status, actor, detail) "
                              "VALUES (?,?,?,?,?)", (aid, now, "accepted", actor, summary))
        except Exception as e:                                   # noqa: BLE001
            if "UNIQUE" in str(e) and "idem" in str(e):
                ex = self.db.query_one("SELECT action_id FROM cc_actions WHERE idem_key=?", (idem,))
                return {**self.action_view(ex["action_id"]), "duplicate": True}
            raise
        if dup:
            return {**self.action_view(dup), "duplicate": True}
        self._notify()
        return self.action_view(aid)

    def _create_client_action(self, actor: str, projects: list, body: dict, scopes, kind: str,
                              idem: str) -> dict:
        """client_restart / client_reload_kilo_config: workstation-scoped, operator
        sessions without a project restriction, one live action per component.
        Refused when no Foundry Client has heart-beated (nothing could claim it)."""
        if scopes is not None and not {"operator", "admin"} & set(scopes or []):
            raise ControlError("stack actions need an operator session", "forbidden", 403)
        if projects:
            raise ControlError("the workstation stack is not project-scoped; it needs an operator "
                               "session that is not restricted to projects", "forbidden", 403)
        if kind == "client_restart":
            comp = _s(body.get("component"), 40)
            if comp not in CLIENT_COMPONENTS:
                raise ControlError(f"component must be one of {', '.join(CLIENT_COMPONENTS)}")
            force = body.get("force", False)
            if not isinstance(force, bool):
                raise ControlError("force must be true or false")
            payload = {"component": comp, "force": force}
        elif kind == "client_service_enable":
            comp = _s(body.get("component"), 40)
            if comp not in CLIENT_TOGGLE:
                raise ControlError(f"component must be one of {', '.join(CLIENT_TOGGLE)}")
            en = body.get("enabled")
            if not isinstance(en, bool):
                raise ControlError("enabled must be true or false")
            payload = {"component": comp, "enabled": en}
        else:
            comp = "kilo"
            payload = {}
        summary = self._summary(kind, payload, comp)
        chat = body.get("chat")
        if isinstance(chat, dict):
            payload["chat"] = {k: _s(chat.get(k), 80) for k in ("thread", "turn", "call")}
        if not self.client_sources():
            raise ControlError("no Foundry Client has reported to this router; start the client on "
                               "the workstation with a router key (docs/CLIENT_MANAGER.md)",
                               "no_client", 409)
        if not self.rate_ok(actor):
            raise ControlError("too many control actions; wait a minute", "rate_limited", 429)
        st = self.settings()
        now = self.clock()
        aid = f"act-{uuid.uuid4().hex[:16]}"
        dup = None
        try:
            with self._tx() as c:
                # task_id carries the component: one live stack action per component
                # (the view is read after the transaction: the db lock is not re-entrant)
                # restarts and reloads share one slot per component; switching a service on
                # or off is its own kind (a restart in flight must not swallow it)
                same = (("client_service_enable",) if kind == "client_service_enable"
                        else tuple(k for k in CLIENT_ACTIONS if k != "client_service_enable"))
                live = self._rows(c, "SELECT action_id FROM cc_actions WHERE kind IN ("
                                     + ",".join("?" * len(same)) + ") AND "
                                     "task_id=? AND status IN ('accepted','claimed','queued',"
                                     "'delivered') ORDER BY created_ts DESC LIMIT 1",
                                  (*same, comp))
                if live:
                    dup = live[0]["action_id"]
                    raise _Dup()
                seq = self._feed(c, "action", "", "", aid)
                c.execute("INSERT INTO cc_actions (action_id, idem_key, actor, kind, project_id, "
                          "task_id, run_id, session_id, request_id, payload, summary, expected, "
                          "status, status_detail, created_ts, expires_ts, updated_ts, seq) VALUES "
                          "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          (aid, idem, actor, kind, "", comp, "", "", "", _j(payload), summary,
                           _j({"component": comp}), "accepted",
                           "stored by Foundry; waiting for the Foundry Client to claim it", now,
                           now + st["action_ttl_s"], now, seq))
                c.execute("INSERT INTO cc_action_log (action_id, ts, status, actor, detail) "
                          "VALUES (?,?,?,?,?)", (aid, now, "accepted", actor, summary))
        except _Dup:
            return {**self.action_view(dup), "duplicate": True}
        except Exception as e:                                   # noqa: BLE001
            if "UNIQUE" in str(e) and "idem" in str(e):
                ex = self.db.query_one("SELECT action_id FROM cc_actions WHERE idem_key=?", (idem,))
                return {**self.action_view(ex["action_id"]), "duplicate": True}
            raise
        self._notify()
        return self.action_view(aid)

    def claim_client(self, source_id: str, limit: int = 20, client_id: str = "") -> list[dict]:
        """Hand pending stack actions to a Foundry Client. Only a source whose
        last heartbeat was kind `client` and declared stack_control gets them;
        an action this source claimed but never reported is offered again."""
        if not source_id:
            raise ControlError("source_id is required")
        src = self.db.query_one("SELECT kind FROM cc_sources WHERE source_id=?", (source_id,))
        if not src or src["kind"] != "client":
            raise ControlError(f"{source_id} has not heart-beated as a client", "unknown_source", 409)
        if CLIENT_FEATURE not in self.source_feature_set(source_id):
            raise ControlError(f"{source_id} does not declare {CLIENT_FEATURE}", "forbidden", 403)
        if self.source_compat(source_id) == "refuse":
            raise ControlError(f"{source_id} is refused by the version gate", "version_refused", 409)
        now = self.clock()
        kq = ",".join("?" * len(CLIENT_ACTIONS))
        out = []
        with self._tx() as c:
            rows = self._rows(c, f"SELECT * FROM cc_actions WHERE kind IN ({kq}) AND ((status="
                                 f"'accepted' AND expires_ts >= ?) OR (claimed_by=? AND status="
                                 f"'claimed' AND claimed_ts < ?)) ORDER BY created_ts LIMIT ?",
                              (*CLIENT_ACTIONS, now, source_id, now - 60, max(1, min(50, limit))))
            rows += self._talk_rows(c, TALK_CLIENT_ACTIONS, [""], source_id, client_id, now)
            for r in rows:
                if r["status"] == "accepted":
                    c.execute("UPDATE cc_actions SET status='claimed', claimed_by=?, claimed_ts=?, "
                              "updated_ts=?, status_detail=? WHERE action_id=?",
                              (source_id, now, now, "claimed by the Foundry Client", r["action_id"]))
                    c.execute("INSERT INTO cc_action_log (action_id, ts, status, actor, detail) "
                              "VALUES (?,?,?,?,?)", (r["action_id"], now, "claimed", source_id, ""))
                    self._feed(c, "action", "", "", r["action_id"])
                out.append({"action_id": r["action_id"], "kind": r["kind"], "actor": r["actor"],
                            "component": r["task_id"], "payload": _uj(r["payload"], {}),
                            "created_ts": r["created_ts"], "expires_ts": r["expires_ts"],
                            "reoffered": r["status"] != "accepted"})
        if out:
            self._notify()
        return out

    def _create_project_action(self, actor: str, projects: list, body: dict, scopes, kind: str,
                               idem: str, pid: str, tid: str) -> dict:
        """project_pause / project_resume: project-scoped (task id optional, no
        task-state stale check), operator sessions only, one at a time. A second
        request while one is in flight returns that one (duplicate: true); a
        pause of a project that is already paused is 409 `duplicate`."""
        if scopes is not None and not {"operator", "admin"} & set(scopes or []):
            raise ControlError("pausing or resuming a project needs an operator session",
                               "forbidden", 403)
        if not pid:
            raise ControlError("project_id is required")
        if projects and pid not in projects:
            raise ControlError("this operator may not act on that project", "forbidden", 403)
        note = str(body.get("note") or "").strip()
        if len(note) > MAX_PAUSE_NOTE:
            raise ControlError(f"note is over {MAX_PAUSE_NOTE} characters")
        if kind == "project_pause":
            mode = body.get("mode") or "safe"
            if mode not in PAUSE_MODES:
                raise ControlError("mode must be 'safe' or 'now'")
            if not note:
                raise ControlError("a note is required (say why, e.g. 'upgrading to v0.122.3')")
            rau = body.get("resume_after_upgrade", False)
            if not isinstance(rau, bool):
                raise ControlError("resume_after_upgrade must be true or false")
            payload = {"mode": mode, "note": note}
            if rau:
                payload["resume_after_upgrade"] = True
        else:
            payload = {"note": note}
        if not self.rate_ok(actor):
            raise ControlError("too many control actions; wait a minute", "rate_limited", 429)
        st = self.settings()
        now = self.clock()
        aid = f"act-{uuid.uuid4().hex[:16]}"
        summary = self._summary(kind, payload, pid)
        dup = None
        try:
            with self._tx() as c:
                last, status = self._project_pause_state(c, pid)
                paused = bool((status or {}).get("paused"))
                up = (status or {}).get("upgrade_resume") or {}
                if (last and last["kind"] == "project_pause" and last["status"] == "applied"
                        and not paused and (up.get("ts") or 0) >= (last.get("created_ts") or 0)):
                    # the coordinator resumed that pause itself after an upgrade:
                    # it is no longer the project's current pause
                    last = None
                live_same = bool(last and last["kind"] == kind and last["status"] in LIVE_ACTION)
                resuming = bool(last and last["kind"] == "project_resume"
                                and last["status"] in LIVE_ACTION)
                if live_same:
                    dup = last["action_id"]                      # one in flight: that one
                elif kind == "project_pause" and (
                        (last and last["kind"] == kind) or (paused and not resuming)):
                    raise ControlError(f"{pid} is already paused; resume it first", "duplicate",
                                       409, current=last["action_id"] if last else "")
                elif kind == "project_resume" and not paused and not (
                        last and last["kind"] == "project_pause"):
                    raise ControlError(f"{pid} is not paused", "not_paused", 409)
                if dup is None:
                    expected = {"project_paused": paused if status is not None else None}
                    seq = self._feed(c, "action", pid, "", aid)
                    c.execute("INSERT INTO cc_actions (action_id, idem_key, actor, kind, project_id, "
                              "task_id, run_id, session_id, request_id, payload, summary, expected, "
                              "status, status_detail, created_ts, expires_ts, updated_ts, seq) VALUES "
                              "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                              (aid, idem, actor, kind, pid, tid, "", "", "", _j(payload), summary,
                               _j(expected), "accepted",
                               "stored by Foundry; waiting for the coordinator to claim it", now,
                               now + st["action_ttl_s"], now, seq))
                    c.execute("INSERT INTO cc_action_log (action_id, ts, status, actor, detail) "
                              "VALUES (?,?,?,?,?)", (aid, now, "accepted", actor, summary))
        except Exception as e:                                   # noqa: BLE001
            if "UNIQUE" in str(e) and "idem" in str(e):
                ex = self.db.query_one("SELECT action_id FROM cc_actions WHERE idem_key=?", (idem,))
                return {**self.action_view(ex["action_id"]), "duplicate": True}
            raise
        if dup:
            return {**self.action_view(dup), "duplicate": True}
        self._notify()
        return self.action_view(aid)

    @staticmethod
    def _summary(kind: str, p: dict, tid: str) -> str:
        """What the audit log shows: no answer/instruction body (it may hold
        sensitive text); length only."""
        if kind == "project_pause":
            return (f"pause project {tid} ({'at a safe point' if p.get('mode') == 'safe' else 'now'})"
                    + ("; resume automatically after an upgrade" if p.get("resume_after_upgrade")
                       else "") + f": {p.get('note') or ''}")[:300]
        if kind == "project_resume":
            return (f"resume project {tid}" + (f": {p['note']}" if p.get("note") else ""))[:300]
        if kind in LEAD_ACTIONS:
            verb = {"lead_case_pause": "pause", "lead_case_takeover": "take over",
                    "lead_case_instruct": "instruct", "lead_case_resume": "resume"}[kind]
            return (f"{verb} recovery case {p.get('case_id')} ({tid})"
                    + (f", note {len(p.get('note') or '')} chars" if p.get("note") else ""))[:300]
        if kind == "lanes":
            return f"proactive lanes {'paused' if p.get('paused') else 'un-paused'} ({tid})"
        if kind in MEMORY_ACTIONS:
            verb = "add to" if kind == "memory_add" else "edit"
            return (f"memory {verb} {p.get('file')} > {p.get('heading')} ({tid}), "
                    f"{len(p.get('text') or '')} chars")[:300]
        if kind in PLAYBOOK_ACTIONS:
            verb = "add to" if kind == "playbook_add" else "edit"
            return (f"playbook {verb} {p.get('file')} > {p.get('heading')}, "
                    f"{len(p.get('text') or '')} chars")[:300]
        if kind == "client_restart":
            return f"restart {p.get('component')} ({'now' if p.get('force') else 'at a safe point'})"
        if kind == "client_reload_kilo_config":
            return "reload kilo.jsonc into the Kilo server"
        if kind in TRACK_ACTIONS:
            return ControlCenter._track_payload(kind, {**p, "name": p.get("name") or tid})[1][:300]
        if kind == "client_service_enable":
            return f"{'enable' if p.get('enabled') else 'disable'} {p.get('component')}"
        if kind == "queue_approve":
            return f"approve {tid} onto the queue ({len(p.get('deps') or [])} dep(s))"
        if kind == "queue_reorder":
            return f"move {tid} to position {p.get('position')}"
        if kind == "queue_deps":
            return f"{tid} depends on {', '.join(p.get('deps') or []) or 'nothing'}"[:300]
        if kind == "queue_requeue":
            return f"re-queue {tid}: {p.get('reason') or ''}"[:300]
        if kind in ORDER_ACTIONS:
            try:
                return ControlCenter._order_payload(kind, {**p, "order_kind": p.get("kind")})[1][:300]
            except ControlError:
                return kind.replace("_", " ")
        if kind in EDITS_ACTIONS:
            return (f"Studio hand edits {p.get('id')}: {p.get('choice')}"
                    + (f" ({len(p.get('confirm') or [])} script(s) confirmed)"
                       if p.get("choice") == "discard" else ""))[:300]
        if kind == "prep_add":
            return (f"queue repo change ({p.get('kind')}) in {tid}: {p.get('message') or ''}"
                    + (f" after {p.get('after_task')}" if p.get("after_task") else ""))[:300]
        if kind == "prep_remove":
            return f"remove repo change {p.get('id')} ({tid})"
        if kind == "prep_reorder":
            return f"move repo change {p.get('id')} to position {p.get('position')} ({tid})"
        if kind == "prep_run_now":
            return f"land repo changes in {tid} at the next safe point (retry failed)"
        if kind == "grade_work":
            return {"count": "count what became of the sessions of the finished sprints",
                    "write": "grade the sessions of the finished sprints",
                    "stop": "stop grading the finished sprints"}.get(p.get("op"), "grades") + f" ({tid})"
        if kind == "memory_check":
            return f"look the notes through ({tid})"
        if kind == "example_hide":
            return (f"never show {p.get('card')} as a worked example" if p.get("hidden") else
                    f"{p.get('card')} may be shown as a worked example again") + f" ({tid})"
        if kind == "fixed_tasks":
            return "fixed test tasks: " + {"collect": "collect tasks", "start": f"compare ({p.get('what')})", "pause": "pause",
                                           "go_on": "go on", "stop": "stop", "task": "one task in or out"}[p["op"]] + f" ({tid})"
        if kind == "replay":
            return f"replay set: {p.get('op')}" + (
                f" (checks agreed before the build, built by {p['now']['persona'] or 'its own builder'})"
                if p.get("op") == "start" and p.get("mode") == "checks" else
                f" ({p.get('mode')}: {p['now']['persona'] or 'as now'} against {p['new']['persona'] or 'as now'})"
                if p.get("op") == "start" else "") + f" ({tid})"
        if kind == "kit_status":
            return f"check {tid}'s kit (kit status)"
        if kind == "kit_upgrade":
            return f"upgrade {tid}'s kit (a branch queued as a Repo change)"
        if kind == "decision_answer":
            return (f"answer decision {p.get('decision_id')} ({p.get('decision_kind') or '?'}) as "
                    f"{p.get('authority')}" + (" · option chosen" if p.get("option") else "")
                    + f", {len(p.get('answer') or '')} chars")
        if kind == "answer_question":
            return f"answer {len(p.get('answers') or [])} question(s), " \
                   f"{sum(len(x) for a in p.get('answers') or [] for x in a)} chars"
        if kind == "reply_permission":
            return f"permission reply: {p.get('reply')}"
        if kind == "instruction":
            return f"instruction ({p.get('delivery')}, {p.get('scope')}), {len(p.get('text') or '')} chars"
        if kind in ("approve_review", "reject_review"):
            return f"{kind.split('_')[0]} {p.get('approval_kind')} @ {str(p.get('revision'))[:12]}" + (
                f" ({p.get('mode')})" if p.get("mode") else "")
        return f"{kind} {tid}" + (f": {p.get('reason') or p.get('resolution') or ''}"[:200]
                                  if p else "")

    def action_view(self, action_id: str, with_log: bool = True) -> Optional[dict]:
        a = self.db.query_one("SELECT action_id, actor, kind, project_id, task_id, run_id, session_id, "
                              "request_id, summary, expected, status, status_detail, created_ts, "
                              "expires_ts, claimed_by, claimed_ts, updated_ts, result, seq FROM "
                              "cc_actions WHERE action_id=?", (action_id,))
        if not a:
            return None
        a["expected"] = _uj(a["expected"], {})
        a["result"] = _uj(a["result"], {})
        if with_log:
            a["log"] = self.db.query("SELECT ts, status, actor, detail FROM cc_action_log WHERE "
                                     "action_id=? ORDER BY id", (action_id,))
        return a

    def actions(self, projects: list, project: str = "", task: str = "", status: str = "",
                limit: int = 100) -> list[dict]:
        where, args = [], []
        if project:
            where.append("project_id=?")
            args.append(project)
        if task:
            where.append("task_id=?")
            args.append(task)
        if status == "live":
            where.append("status IN ('accepted','claimed','queued','delivered')")
        elif status:
            where.append("status=?")
            args.append(status)
        if projects:
            where.append(f"kind NOT IN ({','.join('?' * len(SLOT_POOL_ACTIONS))})")
            args.extend(SLOT_POOL_ACTIONS)
        pf, pa = self._pfilter(projects)
        rows = self.db.query("SELECT action_id FROM cc_actions WHERE 1=1" + "".join(
            " AND " + w for w in where) + pf + " ORDER BY created_ts DESC LIMIT ?",
                             (*args, *pa, max(1, min(500, limit))))
        return [self.action_view(r["action_id"], with_log=False) for r in rows]

    def _set_action(self, action_id: str, status: str, actor: str, detail: str,
                    result: Optional[dict] = None, claimed_by: str = "") -> Optional[dict]:
        now = self.clock()
        if not self._write_action(action_id, status, actor, detail, result, claimed_by, now):
            return self.action_view(action_id)       # no such action (None), or final is final
        self._notify()
        return self.action_view(action_id)

    def _write_action(self, action_id: str, status: str, actor: str, detail: str,
                      result: Optional[dict], claimed_by: str, now: float) -> bool:
        """The write of _set_action; nothing here may read through self.db (it holds its lock)."""
        with self._tx() as c:
            a = self._rows(c, "SELECT status, project_id, session_id, kind, task_id FROM "
                              "cc_actions WHERE action_id=?", (action_id,))
            if not a or (a[0]["status"] in FINAL_ACTION and a[0]["status"] != status):
                return False
            seq = self._feed(c, "action", a[0]["project_id"], a[0]["session_id"], action_id)
            c.execute("UPDATE cc_actions SET status=?, status_detail=?, updated_ts=?, seq=?, "
                      "result=COALESCE(?, result), claimed_by=COALESCE(NULLIF(?,''), claimed_by), "
                      "claimed_ts=CASE WHEN ?='claimed' THEN ? ELSE claimed_ts END WHERE action_id=?",
                      (status, detail[:1000], now, seq, _j(result) if result is not None else None,
                       claimed_by, status, now, action_id))
            c.execute("INSERT INTO cc_action_log (action_id, ts, status, actor, detail) VALUES "
                      "(?,?,?,?,?)", (action_id, now, status, actor, detail[:1000]))
            if a[0]["kind"] == "unblock" or a[0]["kind"] in LEAD_ACTIONS:
                self._feed(c, "task", a[0]["project_id"], "",
                           f"{a[0]['project_id']}/{a[0]['task_id']}")
        return True

    def cancel_action(self, action_id: str, actor: str, projects: list) -> dict:
        a = self.db.query_one("SELECT * FROM cc_actions WHERE action_id=?", (action_id,))
        if not a or (projects and a["project_id"] not in projects):
            raise ControlError("no such action", "not_found", 404)
        if a["status"] != "accepted":
            raise ControlError(f"action is {a['status']}: the coordinator already has it"
                               + ("; withdraw the queued instruction instead"
                                  if a["status"] == "queued" else ""), "stale_state", 409)
        with self._tx() as c:
            # only if still unclaimed (a claim between the read and here wins)
            n = c.execute("UPDATE cc_actions SET status='cancelled', status_detail=?, updated_ts=? "
                          "WHERE action_id=? AND status='accepted'",
                          (f"cancelled by {actor} before delivery", self.clock(), action_id)).rowcount
            if n:
                self._feed(c, "action", a["project_id"], a["session_id"], action_id)
                c.execute("INSERT INTO cc_action_log (action_id, ts, status, actor, detail) VALUES "
                          "(?,?,?,?,?)", (action_id, self.clock(), "cancelled", actor,
                                          "cancelled before delivery"))
        if not n:
            raise ControlError("the coordinator claimed it a moment ago", "stale_state", 409)
        self._notify()
        return self.action_view(action_id)

    # coordinator side (orchestration scope)

    def _talk_rows(self, c, kinds: tuple, projects: list, source_id: str, client_id: str, now: float) -> list:
        """v0.181.434: the orders of agreed plans that are for this source and this key, open or
        claimed by it and never reported. Called inside a transaction."""
        rows = self._rows(c, f"SELECT * FROM cc_actions WHERE kind IN ({','.join('?' * len(kinds))}) AND "
                             f"project_id IN ({','.join('?' * len(projects))}) AND ((status='accepted' AND "
                             "expires_ts >= ?) OR (claimed_by=? AND status='claimed' AND claimed_ts < ?)) "
                             "ORDER BY created_ts LIMIT 20", (*kinds, *projects, now, source_id, now - 60))
        return [r for r in rows if self._talk_for(r, source_id, client_id)]

    @staticmethod
    def _talk_for(row: dict, source_id: str, client_id: str) -> bool:
        want = _uj(row.get("expected"), {}) or {}
        return bool(client_id) and (want.get("source"), want.get("client_id")) == (source_id, client_id)

    def claim(self, source_id: str, projects: list, allowed: list, limit: int = 20,
              exclude: tuple = (), client_id: str = "") -> list[dict]:
        """Hand pending actions to the coordinator that owns the engine. A claim
        is atomic; an action claimed but never reported back is offered again
        to the same source so it can reconcile (never re-applied blindly: the
        coordinator keys every action in its own store)."""
        if not source_id or not projects:
            raise ControlError("source_id and projects are required")
        if self.source_compat(source_id) == "refuse":
            raise ControlError(f"{source_id} is refused by the version gate (see its heartbeat "
                               "compat); no actions are handed out", "version_refused", 409)
        if allowed:
            projects = [p for p in projects if p in allowed]
        if not projects:
            return []
        now = self.clock()
        q = ",".join("?" * len(projects))
        out = []
        # an action kind the source never declared is not handed to it: it stays
        # accepted (another, capable source may claim it) with the reason shown
        feats = self.source_feature_set(source_id)
        withheld = [k for k, f in FEATURE_GATED_ACTIONS.items() if f not in feats]
        # v0.181.324: kinds this caller never gets (a user's key: the slot pool's orders)
        skip = withheld + [k for k in (*exclude, *TALK_ACTIONS) if k not in withheld]
        wq = (f" AND kind NOT IN ({','.join('?' * len(skip))})") if skip else ""
        noted = False
        with self._tx() as c:
            for k in withheld:
                why = (f"waiting: {source_id} does not declare the {FEATURE_GATED_ACTIONS[k]} "
                       f"feature (upgrade the coordinator); not handed out")
                for r in self._rows(c, f"SELECT action_id, project_id, session_id, status_detail "
                                       f"FROM cc_actions WHERE project_id IN ({q}) AND kind=? AND "
                                       f"status='accepted' AND expires_ts >= ?",
                                    (*projects, k, now)):
                    if r["status_detail"] != why:
                        c.execute("UPDATE cc_actions SET status_detail=?, updated_ts=? WHERE "
                                  "action_id=?", (why, now, r["action_id"]))
                        c.execute("INSERT INTO cc_action_log (action_id, ts, status, actor, detail) "
                                  "VALUES (?,?,?,?,?)", (r["action_id"], now, "accepted", source_id,
                                                         why))
                        self._feed(c, "action", r["project_id"], r["session_id"], r["action_id"])
                        noted = True
            # re-offered to the same source: claimed but never reported (it can
            # reconcile from its own store), and replies it is still waiting to
            # send because the engine hadn't recorded the question yet
            rows = self._rows(c, f"SELECT * FROM cc_actions WHERE project_id IN ({q}) AND ((status="
                                 f"'accepted' AND expires_ts >= ?) OR (claimed_by=? AND ((status="
                                 f"'claimed' AND claimed_ts < ?) OR (status='queued' AND kind IN "
                                 f"('answer_question','reply_permission') AND expires_ts >= ?)))){wq} "
                                 f"ORDER BY created_ts LIMIT ?",
                              (*projects, now, source_id, now - 60, now, *skip, limit))
            rows += self._talk_rows(c, TALK_SPRINT_ACTIONS, projects, source_id, client_id, now)
            for r in rows:
                if r["kind"] == "owner_act":
                    try:
                        why = self.owner_act_check(c, r, source_id, now) if self.owner_act_check else None
                    except Exception:                                        # noqa: BLE001
                        log.exception("the act %s could not be checked", r["action_id"])
                        why = "it could not be checked"            # this one alone: the others go out
                    if why and r["status"] == "claimed":
                        # fetched once already: it may be done, so it goes out as too late. The gate then
                        # only says what became of it
                        r["expires_ts"], why = 1.0, ""
                    if why:
                        c.execute("UPDATE cc_actions SET status='cancelled', status_detail=?, updated_ts=? "
                                  "WHERE action_id=?", (why[:500], now, r["action_id"]))
                        c.execute("INSERT INTO cc_action_log (action_id, ts, status, actor, detail) "
                                  "VALUES (?,?,?,?,?)", (r["action_id"], now, "cancelled", "foundry", why[:500]))
                        self._feed(c, "action", r["project_id"], r["session_id"], r["action_id"])
                        noted = True
                    if why != "":
                        continue
                if r["kind"] == "prep_add" and PREP_LIMITED_FEATURE not in feats and \
                        _uj(r["payload"], {}).get("limited"):
                    # taken back to an older version since: it would not look at the files
                    why = (f"waiting: {source_id} does not declare the {PREP_LIMITED_FEATURE} "
                           "feature (upgrade the coordinator); not handed out")
                    if r["status_detail"] != why:
                        c.execute("UPDATE cc_actions SET status_detail=?, updated_ts=? WHERE "
                                  "action_id=?", (why, now, r["action_id"]))
                        self._feed(c, "action", r["project_id"], r["session_id"], r["action_id"])
                        noted = True
                    continue
                if r["status"] == "accepted":
                    c.execute("UPDATE cc_actions SET status='claimed', claimed_by=?, claimed_ts=?, "
                              "updated_ts=?, status_detail=? WHERE action_id=?",
                              (source_id, now, now, "claimed by the coordinator", r["action_id"]))
                    c.execute("INSERT INTO cc_action_log (action_id, ts, status, actor, detail) "
                              "VALUES (?,?,?,?,?)", (r["action_id"], now, "claimed", source_id, ""))
                    self._feed(c, "action", r["project_id"], r["session_id"], r["action_id"])
                out.append({"action_id": r["action_id"], "kind": r["kind"], "actor": r["actor"],
                            "project_id": r["project_id"], "task_id": r["task_id"],
                            "session_id": r["session_id"], "request_id": r["request_id"],
                            "payload": _uj(r["payload"], {}), "expected": _uj(r["expected"], {}),
                            "created_ts": r["created_ts"], "expires_ts": r["expires_ts"],
                            "reoffered": r["status"] != "accepted"})
        if out or noted:
            self._notify()
        return out

    def add_report_hook(self, fn: Callable[[dict, str, dict], None]) -> None:
        if fn not in self._report_hooks:
            self._report_hooks.append(fn)

    def slot_action(self, actor: str, kind: str, pid: str, payload: dict, summary: str) -> dict:
        """Queue a slot-pool order for a project's coordinator (slot_pool.py only). A slot_ask is
        worth answering for a few minutes only."""
        if kind not in SLOT_POOL_ACTIONS:
            raise ControlError(f"kind must be one of {', '.join(SLOT_POOL_ACTIONS)}")
        if not pid:
            raise ControlError("project_id is required")
        st = self.settings()
        now = self.clock()
        aid = f"act-{uuid.uuid4().hex[:16]}"
        with self._tx() as c:
            seq = self._feed(c, "action", pid, "", aid)
            c.execute("INSERT INTO cc_actions (action_id, idem_key, actor, kind, project_id, "
                      "task_id, run_id, session_id, request_id, payload, summary, expected, "
                      "status, status_detail, created_ts, expires_ts, updated_ts, seq) VALUES "
                      "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (aid, f"slot-{uuid.uuid4().hex}", actor, kind, pid, "", "", "", "",
                       _j(payload), summary[:300], _j({}), "accepted",
                       "stored by Foundry; waiting for the coordinator to claim it", now,
                       now + (min(300, st["action_ttl_s"]) if kind == "slot_ask"
                              else st["action_ttl_s"]), now, seq))
            c.execute("INSERT INTO cc_action_log (action_id, ts, status, actor, detail) "
                      "VALUES (?,?,?,?,?)", (aid, now, "accepted", actor, summary[:300]))
        self._notify()
        return self.action_view(aid)

    def talk_action(self, actor: str, kind: str, pid: str, plan: str, payload: dict, summary: str,
                    source_id: str, client_id: str, key: str) -> dict:
        """File an order of an agreed plan (v0.181.434, talk_tools.py only). `plan`: its number.
        The same key gives the same order back: one yes, one making."""
        if kind not in TALK_ACTIONS:
            raise ControlError(f"kind must be one of {', '.join(TALK_ACTIONS)}")
        if not (source_id and client_id and plan and key):
            raise ControlError("an order of a plan needs its machine, its key and its number")
        now, aid = self.clock(), f"act-{uuid.uuid4().hex[:16]}"
        with self._tx() as c:
            had = self._rows(c, "SELECT action_id FROM cc_actions WHERE idem_key=?", (f"talk-{key}",))
            if not had:
                seq = self._feed(c, "action", pid, "", aid)
                c.execute("INSERT INTO cc_actions (action_id, idem_key, actor, kind, project_id, task_id, "
                          "run_id, session_id, request_id, payload, summary, expected, status, "
                          "status_detail, created_ts, expires_ts, updated_ts, seq) VALUES "
                          "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          (aid, f"talk-{key}", actor, kind, pid, plan, "", "", "", _j(payload), summary[:300],
                           _j({"source": source_id, "client_id": client_id}), "accepted",
                           "stored by Foundry; waiting for that machine to take it", now, now + TALK_TTL_S,
                           now, seq))
                c.execute("INSERT INTO cc_action_log (action_id, ts, status, actor, detail) "
                          "VALUES (?,?,?,?,?)", (aid, now, "accepted", actor, summary[:300]))
        self._notify()
        return self.action_view(had[0]["action_id"] if had else aid)

    def owner_act(self, actor: str, pid: str, tid: str, payload: dict, summary: str, source: str,
                  ttl_s: float) -> str:
        """Queue one act of the watching Owner (owner_acts.py only; no route, key or chat sends this kind)
        for the coordinator that was seen. Its `ref` is the key: the same one is stored once. One that no
        coordinator fetched, or that came too late, makes room for the same again."""
        now, key = self.clock(), f"owner-act-{payload['ref']}"
        aid = f"act-{uuid.uuid4().hex[:16]}"
        with self._tx() as c:
            old = self._rows(c, "SELECT action_id, status, expires_ts FROM cc_actions WHERE idem_key=?", (key,))
            if old and not (old[0]["status"] in ("expired", "cancelled", "rejected")
                            or old[0]["status"] == "accepted" and now > float(old[0]["expires_ts"] or 0)):
                return old[0]["action_id"]
            if old:
                c.execute("UPDATE cc_actions SET idem_key=idem_key || ':' || action_id, status=CASE status WHEN 'accepted' "
                          "THEN 'expired' ELSE status END WHERE idem_key=?", (key,))
            seq = self._feed(c, "action", pid, "", aid)
            c.execute("INSERT INTO cc_actions (action_id, idem_key, actor, kind, project_id, task_id, run_id, "
                      "session_id, request_id, payload, summary, expected, status, status_detail, created_ts, "
                      "expires_ts, updated_ts, seq) VALUES (?,?,?,'owner_act',?,?,'','','',?,?,?,'accepted',?,?,?,?,?)",
                      (aid, key, actor, pid, tid, _j(payload), summary[:300], _j({"source": source}),
                       "stored by Foundry; waiting for the coordinator to claim it", now, now + ttl_s, now, seq))
            c.execute("INSERT INTO cc_action_log (action_id, ts, status, actor, detail) VALUES (?,?,?,?,?)",
                      (aid, now, "accepted", actor, summary[:300]))
        self._notify()
        return aid

    def coordinator_online(self, project: str, feature: str = "") -> bool:
        """A coordinator that declared the project has a fresh heartbeat (and, with feature,
        declared that feature)."""
        for s in self.sources([project]):
            if s.get("kind") == "coordinator" and s.get("fresh") and (
                    not feature or feature in ((s.get("detail") or {}).get("features") or [])):
                return True
        return False

    def report(self, action_id: str, source_id: str, status: str, detail: str,
               result: Optional[dict] = None, client_id: str = "") -> dict:
        if status not in ("queued", "delivered", "applied", "rejected", "failed"):
            raise ControlError("status must be queued|delivered|applied|rejected|failed")
        a = self.db.query_one("SELECT * FROM cc_actions WHERE action_id=?", (action_id,))
        if not a or a["claimed_by"] != source_id:
            raise ControlError("unknown action for this source", "not_found", 404)
        if a["kind"] in TALK_ACTIONS and not self._talk_for(a, source_id, client_id):
            raise ControlError("unknown action for this source", "not_found", 404)
        v = self._set_action(action_id, status, source_id, detail or status, result=result or {})
        # reported again: an alert raised since is about something newer
        applied = status == "applied" and a["status"] != "applied"
        if applied and a["request_id"]:
            self._resolve(f"pending:{a['request_id']}", f"answered by {a['actor']}", "answered")
        if applied and a["kind"] == "decision_answer":
            did = (_uj(a.get("payload"), {}) or {}).get("decision_id")
            if did:
                self._resolve(f"decision:{a['project_id']}:{a['task_id']}:{did}",
                              f"answered by {a['actor']} (operator)", "answered")
        if applied and a["kind"] in ("approve_review", "reject_review"):
            for al in self.db.query(f"SELECT dedupe_key FROM cc_alerts WHERE {_KEY_STARTS} AND "
                                    "status IN ('new','acknowledged')",
                                    (f"approval:{a['project_id']}:{a['task_id']}:",)):
                self._resolve(al["dedupe_key"], f"decided by {a['actor']}", "answered")
        for fn in list(self._report_hooks):
            try:
                fn(dict(a), status, dict(result or {}))
            except Exception:                                    # noqa: BLE001
                log.exception("report hook failed for %s", action_id)
        return v

    # ------------------------------------------------------------------ retention

    def prune(self, gate=None) -> int:
        """Retention, a slice of each table at a time (Database.delete_in_steps): one
        DELETE over cc_parts read the whole table with the database lock held and froze
        the router for two minutes at startup and again every hour. True = the table
        only grows at its new end, so the walk stops at the first slice with nothing old.

        v0.181.297: with a `gate` (training_vault.Gate; the router's hourly retention
        passes one) the transcript and history tables in ARCHIVED_TABLES lose a row only
        once its copy is verified on the training archive."""
        st = self.settings()
        cut = self.clock() - st["retention_days"] * 86400
        acut = self.clock() - st["action_retention_days"] * 86400
        n = 0
        if gate is not None and getattr(gate, "waits", ""):
            # v0.181.430: the archive waits for the secrets: nothing goes meanwhile but sign-ins
            # that ended. The gate notes which tables have something old
            for table in sorted(ARCHIVED_TABLES & {"cc_parts", "cc_coord_events", "cc_feed"}):
                gate.table(self.db, table, "ts < ?", (cut,), ordered=True, kind=f"router-{table}")
            return self.db.delete_in_steps("cc_op_sessions", "expires_ts < ?", (self.clock(),))
        # a source not seen for that long is gone: it raises no "stale" alert any more
        for s in self.db.query("SELECT source_id FROM cc_sources WHERE last_seen < ?", (acut,)):
            self.db.execute("DELETE FROM cc_sources WHERE source_id=? AND last_seen < ?",
                            (s["source_id"], acut))
            n += 1
            self._resolve(f"stale:{s['source_id']}", "the source has been gone too long: removed")
        # v0.181.282: parts, Blender runs and coordinator events go by their own time
        # too, not only when they last arrived (_past_retention: re-sent history)
        own = "((ts > 0 AND ts < ?) OR received_ts < ?)"
        for table, where, arg, ordered in (
                ("cc_parts", own, (cut, cut), True),
                ("cc_messages", "COALESCE(completed_ts, created_ts, 0) < ?", cut, False),
                ("cc_sessions", "updated_ts < ?", cut, False),
                ("cc_feed", "ts < ?", cut, True),
                ("cc_pending", "status='resolved' AND resolved_ts < ?", cut, False),
                ("cc_transitions", "ts < ?", acut, True),
                ("cc_alerts", "status NOT IN ('new','acknowledged') AND updated_ts < ?", acut, False),
                ("cc_alert_log", "ts < ?", acut, True),
                ("cc_actions", "status IN ('applied','rejected','failed','expired','cancelled') "
                               "AND updated_ts < ?", acut, False),
                ("cc_action_log", "ts < ?", acut, True),
                ("cc_op_sessions", "expires_ts < ?", self.clock(), False),
                ("cc_drafts", "updated_ts < ?", cut, False),
                ("cc_lane_units", "received_ts < ?", cut, False),
                ("cc_artifacts", "received_ts < ?", cut, False),
                ("cc_build_runs", own, (cut, cut), False),
                ("cc_batches", "ts < ?", cut, False),
                ("cc_coord_events", own, (cut, cut), True)):
            params = arg if isinstance(arg, tuple) else (arg,)
            if gate is not None and table in ARCHIVED_TABLES:
                n += gate.table(self.db, table, where, params, ordered=ordered,
                                kind=f"router-{table}")
            elif gate is not None:
                # v0.181.297: one table's failure does not stop the others
                try:
                    n += self.db.delete_in_steps(table, where, params, ordered=ordered)
                except Exception:                                 # noqa: BLE001
                    log.exception("control-center retention failed for %s", table)
            else:
                n += self.db.delete_in_steps(table, where, params, ordered=ordered)
        return n + self._prune_snapshots(cut)

    def _prune_snapshots(self, cut: float) -> int:
        """Snapshots last confirmed before `cut` go, except the newest of each kind,
        project, session and scope, which is kept whatever its age.

        v0.181.125 still did this in one statement, and it held the database lock for
        92.6 s on the live router: `confirmed_ts` is stored after the snapshot body, so
        testing it reads every body in the table. Now nothing reads a body it will keep:

        * `received_ts` grows with id, so a binary search (about twenty single-row
          reads) finds the first snapshot received after the cut; only ids below it can
          be old enough;
        * the ids to keep come from the columns stored before the body;
        * the rest are deleted a hundred at a time, each DELETE still checking
          `confirmed_ts`, so a snapshot confirmed after the cut stays.

        The reads are on the read-only connection: no lock is held for them."""
        read = getattr(self.db, "ro_query", None) or self.db.query
        lo = (read("SELECT MIN(id) AS a FROM cc_snapshots") or [{}])[0].get("a")
        if lo is None:
            return 0
        a, b = int(lo), int(read("SELECT MAX(id) AS b FROM cc_snapshots")[0]["b"]) + 1
        while a < b:
            mid = (a + b) // 2
            r = read("SELECT id, received_ts FROM cc_snapshots WHERE id >= ? ORDER BY id LIMIT 1",
                     (mid,))
            if not r or (r[0]["received_ts"] or 0) >= cut:
                b = mid
            else:
                a = int(r[0]["id"]) + 1
        bound = a
        if bound <= lo:
            return 0
        keep = {r["id"] for r in read("SELECT MAX(id) AS id FROM cc_snapshots GROUP BY kind, "
                                      "project_id, session_id, scope")}
        off_loop = threading.current_thread() is not threading.main_thread()
        n, start = 0, int(lo)
        while start < bound:
            ids = [r["id"] for r in read("SELECT id FROM cc_snapshots WHERE id >= ? AND id < ? "
                                         "ORDER BY id LIMIT 100", (start, bound))]
            if not ids:
                break
            start = ids[-1] + 1
            dead = [i for i in ids if i not in keep]
            if dead:
                n += self.db.execute_count(
                    f"DELETE FROM cc_snapshots WHERE id IN ({','.join('?' * len(dead))}) "
                    "AND confirmed_ts < ?", (*dead, cut))
                if off_loop:
                    time.sleep(0.004)
        return n

    def capture_boundary(self) -> dict:
        r = self.db.query_one("SELECT MIN(received_ts) AS first, COUNT(*) AS n FROM cc_parts")
        return {"first_part_received_ts": (r or {}).get("first"), "parts": (r or {}).get("n"),
                "retention_days": self.settings()["retention_days"]}
