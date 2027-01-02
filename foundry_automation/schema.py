"""Every automation setting, described once.

The coordinator's profile loader (foundry_coordinator/profile.py) uses the
typed table validators below, and the router's config store uses `FIELDS` to
validate drafts and to describe them to the GUI (GET /admin/api/automation/schema).

A field:
  key        dotted path in the profile ("lead_manager.max_diagnoses"); `*` is a
             name the user picks ("helpers.personas.*", "lanes.*.enabled")
  type       bool | int | float | str | enum | list | map | table
  scope      project  lives in the router document
             local    machine bootstrap or a secret's env-var name: TOML only,
                      never sent to or accepted by the router
             router   the router-wide document (_router)
  apply      live          at once, read on each use (sessions may be running)
             next_session  at once in the coordinator, used from the next session start
                           or prompt; role_rules (Kilo reload), studio.* and slots.*
                           still wait for a safe point (no live session)
             restart       a coordinator restart
  component  which code reads it (for the GUI's "used by")
  role_binding  the role whose persona this field names (C2 role editor)
"""

from __future__ import annotations

import math
import re
from dataclasses import asdict, dataclass
from typing import Any, Optional

PROFILE_SCHEMA = 1

# Roles the coordinator's [roles] table accepts (profile.py).
# visual_judge (v0.181.54): the second vision model that rules on findings a fix round did
# not clear (visual_approval._judge); a direct call, so it has no role rules
PROFILE_ROLES = ("implementer", "planner", "researcher", "reviewer", "deep_reviewer",
                 "visual_reviewer", "visual_judge", "image_generator")
# Roles that carry role rules (permissions / scopes). lead, helper and
# coordinator have no [roles] entry: their personas live in other tables
# (see `role_binding` on the fields).
RULE_ROLES = ("implementer", "lead", "reviewer", "deep_reviewer", "visual_reviewer",
              "planner", "researcher", "helper", "coordinator")
# Lane names (foundry_coordinator/lanes.py LANES). The coordinator also checks
# against its own LANES table; this copy lets the router validate offline.
KNOWN_LANES = ("failure_triage", "incremental_review", "test_design", "proposer", "evidence",
               "handoff", "visual", "research", "preflight", "prework")

ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
SECRETY_KEY = re.compile(r"(api_?key|token|secret|password|passwd)$", re.I)
# v0.181.333: keys that hold the NAME of a secret on Access → Secrets, never its value (the
# Git hosting card's deploy key and mirror token); only a secret's name passes there
SECRET_NAME_KEYS = frozenset({"repo_key_secret", "mirror_key_secret"})
SECRET_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}\Z")
SECRETY_VAL = re.compile(r"^(sk-[A-Za-z0-9_-]{12,}|[A-Fa-f0-9]{40,}|ghp_[A-Za-z0-9]{20,}|"
                         r"eyJ[A-Za-z0-9_-]{20,}\.)")


class SettingsError(ValueError):
    """A setting failed validation. `path` is the dotted key when known."""

    def __init__(self, message: str, path: str = ""):
        super().__init__(message)
        self.path = path


# --------------------------------------------------------------------------- defaults tables
# (moved from foundry_coordinator/profile.py; profile.py re-exports them)

LIFECYCLE_DEFAULTS = {"enabled": False, "evidence": True, "obligations": True, "recovery": True,
                      "readiness": True, "readiness_retry_seconds": 120,
                      "recover_max_parts": 400, "recover_max_seconds": 20,
                      "prompt_cap": 6000,
                      # v0.181.295: read by evidence.py since 0.147.0 but refused by this
                      # strict table, so it could never be set
                      "runtime_bind_window_s": 1800}
_LC_DESC = {
    "enabled": "The sprint lifecycle: evidence ledger, obligations, decisions, recovery and "
               "readiness checks. Off = none of the parts below run.",
    "evidence": "Keep the evidence ledger (each check's result bound to the revision it ran on).",
    "obligations": "Track what a sprint still owes (checks, reviews, approvals) before it may close.",
    "recovery": "Recover evidence from earlier sessions and build repair assignments from it.",
    "readiness": "Check that the environment and tools are ready before a session starts.",
    "readiness_retry_seconds": "Seconds before a sprint blocked on readiness is checked again.",
    "recover_max_parts": "Most transcript parts one recovery scan reads.",
    "recover_max_seconds": "Most seconds one recovery scan may take.",
    "prompt_cap": "Most characters of lifecycle text (assignment, evidence) one prompt carries.",
    "runtime_bind_window_s": "Seconds within which a Studio check with no runtime fingerprint "
                             "may borrow the fingerprint of the same session's verifyLive pass "
                             "(same dependencies, no failed verifyLive between). 0 = off.",
}

# [lead_manager] (v0.123): the last automated recovery tier (lead.py). Off by
# default; disabled means the engine behaves exactly as without it.
LEAD_WRITE_TIMEOUT_MINUTES = 90            # lead_timeout_minutes default with write_access
LEAD_MANAGER_DEFAULTS = {
    "enabled": False,
    "persona": "Foundry-Kilo-Lead-Manager",
    "expected_models": ["claude-opus-5-5"],   # ordered route chain; first = primary route;
                                              # [] = follow the persona's strict route chain
    "agent": "lead",                          # Kilo agent of the lead session (read-only tools)
    "kilo_client": "kilo",                    # Foundry client name of Kilo's worker key (its
                                              # grant of the lead persona is what readiness checks)
    "repair_agent": "",                       # Kilo agent of a coordinator repair session
                                              # ("" = the profile's client.agent)
    "reviewer": "",                           # independent repair reviewer persona
                                              # ("" = roles.deep_reviewer, else roles.reviewer)
    "max_diagnoses": 3,
    "max_candidates": 2,
    "max_upgrades": 1,
    "max_fingerprint_repeats": 1,
    "max_case_minutes": 240,
    "max_quota_calls": 12,
    # per-TASK caps across all of its cases (a game repair commit moves HEAD,
    # so a returning blocker is a repeat, never a fresh budget)
    "max_cases_per_task": 3,
    "max_lead_calls_per_task": 6,
    "max_extra_attempts_per_task": 2,
    "max_upgrade_minutes": 120,               # UPGRADING longer than this -> Victor
    "max_resuming_minutes": 60,               # RESUMING the engine never applied -> Victor
    "lead_timeout_minutes": 45,               # 90 when write_access is on and this is unset
    "extra_attempts": 1,
    "defer_seconds": 300,                     # first DEFERRED backoff (doubles, capped)
    "acceptance_tests": [],                   # game globs a lead assignment may only change
                                              # when its manifest declares them ([] = the
                                              # adapter's test paths, else tests/**,
                                              # *_test.*, *.spec.* ...)
    "repair_broader_tests": ["tests/coordinator"],  # broader suite of a coordinator repair
                                              # when the lead names none
    # 2026-11-02 (GF-LOBBY1): the whole tests/coordinator folder runs ~35 min serially on
    # a busy workstation. "affected" runs only a folder's test files that import a changed
    # module (judged as the folder); "all" runs the folder as named.
    "repair_broader_select": "affected",
    "repair_broader_timeout_minutes": 45,     # the broader pytest run's limit (focused 15)
    "repair_root": "",
    "router_repo": "",
    "supervisor": "manual",                   # manual | supervisor
    # Delegated recovery authority (Victor's policy, on by default when the lead
    # is enabled): the lead's `operate` actions -- executed, journaled and
    # verified by the coordinator, never by the read-only lead session -- clean
    # generated scratch files, extend budgets, resolve routine decisions, raise
    # exhausted recovery bounds and record test-change decisions. A counter
    # limit becomes a journaled delegated round that needs a materially
    # different action, never a question for Victor by itself.
    "full_authority": True,
    # Victor 2026-10-21: write_access gives the lead session full Kilo access to
    # the game workspace (edit, shell, git, Studio MCP, subagents) while it holds
    # the workspace lock, so no primary writes at the same time. It fixes blockers
    # itself, commits with the task prefix, and the coordinator re-verifies.
    # Secrets stay unreadable; the router checkout and coordinator DB stay guarded.
    "write_access": False,
    # Victor 2026-10-21: every role must keep working when paid models are gone, so
    # a local model may be the lead chain's last route (also list it in expected_models).
    "allow_local_route": False,
    "max_delegated_rounds": 12,               # runaway guard per task budget round
    "max_extend_attempts": 3,                 # attempts one extend_budget op may grant
    "max_clean_paths": 20,                    # files one clean_untracked op may remove
}
LEAD_SUPERVISOR_MODES = ("manual", "supervisor")
LEAD_BROADER_SELECT_MODES = ("affected", "all")

# [fast_lane] (UI-T0): named tasks run as one long session verified by the
# project's studio_gate runner (fast_lane.py). Off by default; a task not in
# `tasks` behaves exactly as without it.
FAST_LANE_DEFAULTS = {
    "enabled": False,
    "tasks": [],                              # explicit task ids (no globs)
    # v0.181.304: the Roblox kit's runner (an AU-adapter profile keeps the AU path, profile.py)
    "gate_module": "foundry_coordinator.projects.animaluprising.studio_gate",
    "gate_timeout_minutes": 45,               # a run still going after this = red gate
    "max_red_gates_before_handoff": 2,        # local-primary tasks then auto-request frontier_primary
    "max_vision_rounds": 1,                   # revamp 2026-10-21: one fix round, then accept with notes
    "vision_batch_frames": 20,                # frames per vision call (UI-D1 had ~560 frames)
    # revamp B3/B2/B4 (branch revamp/gate-vision, same names and defaults; that branch
    # also changes max_vision_rounds to 1 and revamp/lead-scope lanes to [] -- take
    # those at the merge, together with the code that reads them)
    "vision_parallel": 4,                     # vision batch calls in flight at once
    "auto_baseline": True,                    # baseline gate at the base commit first
    "early_review": True,                     # review runs alongside vision
    "tick_checklist": True,                   # the coordinator ticks verified checklist rows
    "lanes": [],                              # revamp B5: helpers start on demand only
    # files the runner rewrites on every run ({task} = the task id): never part of the
    # coordinator's clean / unrelated_preserved checks (UI-D1 lost its last attempt to the
    # evidence log, which was already dirty at run start and changed on every gate run)
    "runner_outputs": ["docs/progress/{task}_EVIDENCE_RAW.log"],
    # the runner's capture files: still must be committed (the post-PASS capture commit),
    # but re-rendering or committing one that was dirty at run start is not "touching a
    # pre-existing change"
    "runner_captures": ["docs/evidence/UI-v3/{task}/**"],   # a kit game: profile.py
}

# [studio_calls] (2026-10-27, reports/STUDIO_GATE_SCRIPTED_PLAN.md): the Studio half of a
# sprint gate (the CALLs a session ran one by one) runs as a script (studio_calls.py +
# studio_gate `calls`). Off by default: `enabled = false` is today's flow. With it on, a
# task in `tasks` (or, when `tasks` is empty, every task of `tiers`) asks for the run with a
# STUDIO_GATE block and gets only the failing rows back.
STUDIO_CALLS_DEFAULTS = {
    "enabled": False,
    "tasks": [],                              # explicit task ids; empty = every task of `tiers`
    "tiers": ["A", "B"],
    "auto_verify": False,                     # VERIFYING runs it when the gate is missing/stale
    # 2026-11-14 time-save item 0: while a sprint is mid-build the repair assignment leaves
    # merely-stale GUARD suites (not its own, not red) to the final gate; off = every stale
    # required suite is listed, as before. The closing requirement never changes.
    "defer_guard_suites": False,
    "runner_module": "foundry_coordinator.projects.animaluprising.studio_gate",
    "pipeline_module": "foundry_coordinator.studio_calls",
    "call_timeout_seconds": 120,              # one MCP CALL
    "group_budget_minutes": 10,               # one suite group (a hung group -> UNKNOWN)
    "run_budget_minutes": 30,                 # a whole run (regression other than full)
    "full_run_budget_minutes": 150,           # a whole `full` run
    "host_timeout_minutes": 30,               # gate.ps1's host half (Lune included)
    "stale_status_minutes": 6,                # no CALL progress this long -> killed (tooling)
    "failure_lines": 5,                       # raw failure lines per failing row in the prompt
    # 2026-11-13: BOT_MATCHES blocks (studio_gate bots). One run's wall budget (a Full match
    # is 37-49 min) and the most one block may take, whatever the request asks for
    "bot_run_budget_minutes": 75,
    "bot_block_budget_minutes": 600,
    # 2026-11-14 time-saving item 24: a slot's lanes share ONE checkout, so their Lune spec cache
    # (one file per spec NAME) was overwritten by each other and every gate ran ~2,800 specs cold.
    # true = one cache folder per lane on each slot (AU_LUNE_CACHE_DIR), seeded from the checkout's
    "shared_lune_cache": False,
    # 2026-11-14 item 24b: also ONE shared folder on the workstation (main + every lane); off, as
    # each lane worktree has its own warm cache and one folder would make them overwrite each other
    "shared_lune_cache_workstation": False,
    # 2026-11-14 item 24: before a WORKSTATION gate spawns, check a Studio with the TEST place is
    # connected and no playtest runs; if not, wait and retry (no attempt, no verdict)
    "gate_preflight": False,
    # the runner's files the coordinator commits after a run ({task} = the task id; all
    # closeout-exempt docs/progress/{task}_*, so the gate binding stays PASS)
    "outputs": ["docs/progress/{task}_studio_lines.txt", "docs/progress/{task}_EVIDENCE_RAW.log",
                "docs/progress/{task}_gate_verdicts.json", "docs/progress/{task}_gate_expect.json",
                "docs/progress/{task}_gate_expect_full.json"],
}


# [automation] (revamp B5-B13): the coordinator's own policy knobs. Same keys,
# defaults and rules as foundry_coordinator/automation.py on branch
# revamp/lead-scope (at the merge, that module can import these).
HELPER_MODES = ("on_demand", "proactive")
SCOPE_DEFAULTS = ("deny", "approve")
BUDGET_MODES = ("normal", "save_claude", "save_all")
PLAN_CHECK_MODES = ("warn", "block", "off")
CHECKS_FIRST_MODES = ("off", "trial", "on")
WORK_EXAMPLE_MODES = ("off", "record", "on")
MEMORY_CHOICES = ("files", "words_files")
DEFAULT_SCOPE_RULES = [
    {"name": "gate_runner_boot_and_mounted_rows", "path": "tests/GateRunner.lua",
     "blocks": ["EXPECTED_BOOT", "MOUNTED_TESTS"]},
    {"name": "sprint_gate_manifest", "path": "docs/progress/{task}_gate.json"},
    {"name": "rojo_mapping_for_plan_files", "path": "default.project.json",
     "json_paths_in_plan": True},
    # 2026-10-27: docs/memory is the coordinator's project memory (MEMORY_NOTE commits); a
    # sprint's done_check SCOPE row counts those commits, so a session asking for a memory
    # file gets it at once (GF-GATE1 asked the owner for docs/memory/DECISIONS.md). The
    # grant keeps SCOPE green; the files stay the coordinator's (never in the edit scope)
    {"name": "coordinator_project_memory", "path": "docs/memory/**",
     "reason": "project memory written by the coordinator (MEMORY_NOTE)"},
    # 2026-10-28 HK-CLOSE1: a new tests/RegressionIndex.lua row always bumps the row count
    # the Lune spec pins (112 -> 113); asking the owner for that file stopped the sprint
    {"name": "regression_index_count_spec", "path": "tests/lune/specs/RegressionIndex.spec.luau",
     "reason": "the Lune spec pins the regression index row count; a new index row bumps it"},
    # 2026-10-29 AS-P5: its own capture docs/evidence/AS-P5/proxy_telegraph_*.png failed scope,
    # a grant restarted the session; a sprint's own evidence folder is always its own
    {"name": "sprint_own_evidence", "path": "docs/evidence/{task}/**",
     "reason": "the sprint's own evidence and captures"},
    # 2026-10-29 permissions review: 80 scope decisions in 3 days, 79 approved (75 only
    # after the timeout, each stalling the sprint and often restarting its session). The
    # classes below were approved every time; src/** and other sprints' tests still ask.
    {"name": "sprint_own_progress", "path": "docs/progress/{task}_*",
     "reason": "the sprint's own plan, plan history, evidence log and summary"},
    {"name": "sprint_own_check", "path": "tests/checks/{task_}_check.lua",
     "reason": "the sprint check file done_check requires"},
    {"name": "sprint_own_check_root", "path": "tests/{task_}_check.lua",
     "reason": "the sprint check file done_check requires"},
    {"name": "regression_index_row", "path": "tests/RegressionIndex.lua",
     "reason": "a sprint registers its own suite row in the regression index"},
    {"name": "localization_export", "path": "docs/localization/LocalizationTable.*",
     "reason": "the generated string export (export_strings.luau) after a string change"},
    {"name": "asset_checklist", "path": "assets/source/*/*/checklist.md",
     "reason": "an asset's checklist (docs) ticked by the sprint that touched the asset"},
    {"name": "handoff_note_in_another_plan", "path": "docs/progress/*_PLAN.md",
     "reason": "a hand-off line added to a later sprint's plan (e.g. AS-R4/AS-R7 -> AS-P7)"},
]
AUTOMATION_DEFAULTS: dict = {
    "helpers": "on_demand",
    "helper_git_measure": True,
    "helper_lane_misses": 2,
    "subagents_allowed": ["explore"],
    "scope_auto_approve": [dict(r) for r in DEFAULT_SCOPE_RULES],
    "scope_unlisted_default": "deny",
    # 2026-10-29: one started main-checkout sprint at a time (tracks run beside it)
    "main_one_sprint_at_a_time": True,
    # 2026-11-05 (Victor: "Yes, fixes first"): on a track, a sprint sent back by review
    # (CHANGES_REQUIRED) runs before a new sprint of that track starts
    "track_fixes_first": True,
    # 2026-10-29: rewording rewrote master's history 4x in a night (22:20, 22:47, 01:00,
    # 01:57) and orphaned every branch cut from it (prep landings, tracks); off by default
    "reword_commits": False,
    # 2026-10-29: a track merge / prep landing waiting this long gets the main checkout next
    "landing_drain_minutes": 30,
    # NATIVE_OPERATOR_HELPERS 1: a lane merge waiting in stage `wait` takes the main line's next
    # session boundary, on a clock that survives the wait reason changing, and for a bounded time
    "merge_window": False,
    "merge_window_minutes": 10,
    "merge_window_hold_max_minutes": 25,
    "merge_window_cooldown_minutes": 60,
    # NATIVE_OPERATOR_HELPERS 2: the owner's standing budget approval as a standing order
    "standing_budget_orders": False,
    # NATIVE_OPERATOR_HELPERS 3: planned slot lanes start themselves when their deps merged
    "planned_lanes": False,
    # NATIVE_OPERATOR_HELPERS 4: a red merge gate's Lead repair goes to a free slot
    "merge_red_repair_slot": False,
    # NATIVE_OPERATOR_HELPERS 5: a trial merge per running lane; real conflicts -> a note
    "lane_drift_check": False,
    "lane_drift_every_minutes": 60,
    "lane_drift_min_behind": 25,
    # 2026-10-29: tool-written task files the coordinator commits itself when a sprint
    # reaches verification ({task} = sprint id). plan_new.py --set-next writes the plan
    # history; local sessions left it uncommitted 3x (AS-D13, AS-V03, AS-R7), each a
    # failed clean check and a new session
    "auto_commit_task_files": ["docs/progress/{task}_PLAN_HISTORY.md"],
    "decision_timeout_minutes": 30,
    # 2026-10-28 self-driving part 1: an automation decision (tooling, budget, infra,
    # repeated findings) never times out to "park": it self-repairs, capped per task per
    # day (rolling 24 h); it parks quietly only when the caps are exhausted
    "self_repair": True,
    "self_repair_max_attempts_per_day": 2,
    "self_repair_max_reviews_per_day": 2,
    "self_repair_max_sessions_per_day": 3,
    "self_repair_max_retries_per_day": 3,
    "self_repair_retry_minutes": 10,
    "self_repair_frontier": True,
    "no_progress_sessions": 2,
    "auto_heal_retries": 2,
    "lead_hard_max_calls": 8,
    "lead_report_repairs": 1,
    "infra_retry_max": 5,
    "infra_backoff_seconds": 60,
    "infra_wait_notice_minutes": 30,
    "kilo_restart_drain_minutes": 60,
    # modelwatch.py: which model serves the sprints, and the pause when the paid ones are out
    "served_model_alert": True,
    # quality.py: per ended session the model that served it and its tokens; per review finding
    # what became of it (Automation -> Quality). Off for a game that does not say so
    "quality_records": False,
    # second_look.py: an approved review whose sprint lowered what a test expects is judged once
    # more, by a persona that is neither an author nor the Lead ("" = the deep reviewer's or the
    # reviewer's)
    "second_look": False,
    "second_look_persona": "",
    # review_rule.py: only product, scope and test findings send a sprint back; a share of the
    # approvals gets a blind second review (0 = none; "" = the project's own reviewer)
    "review_product_only": False,
    "blind_review_percent": 0,
    "blind_review_persona": "",
    # replayset.py: past reviews with a known fault, asked again to compare two personas or two
    # sets of rules before one is changed; nothing starts by itself
    "replay_set": False,
    "replay_cases": 30,
    "replay_runs": 3,
    # fixed_tasks.py: small steps of this game's past that a fast test decides, done again by a local
    # persona with and without a help; nothing starts by itself
    "fixed_tasks": False,
    "fixed_tasks_count": 30,
    "fixed_tasks_times": 3,
    "fixed_tasks_minutes": 30,
    "fixed_tasks_attempts": 3,
    # broken_lines.py: lines of a finished sprint broken on purpose in a scratch copy, to see whether
    # a fast test notices (0 = off)
    "broken_lines": 0,
    # picture_labels.py: past judged pictures the owner labels, to learn how often the picture
    # reviewer is right (0 = off)
    "picture_labels": 0,
    # the sessions read docs/rules/short/ where it has a file of the rules (the kit has one)
    "short_rules": False,
    # sizing.py: a sprint planned above this many source lines is split before its first session
    # (0 = off; "" = the project's deep reviewer, else its reviewer)
    "split_sprints_above": 0,
    "split_sprints_persona": "",
    # walk.py: a model plays the game at HEAD as a new player, every N finished sprints, before a
    # milestone sprint and on request; its step list is on the router only (Player walk tab)
    # pictures.py: a picture review that ends: the list first, two fix rounds, then the owner
    "picture_review_ends": False,
    # checks_first.py: a sprint's checks are written, read by someone else and recorded before
    # its build. trial = every second sprint that could take part. "" = the project's reviewer
    "checks_first": "off",
    "checks_first_persona": "",
    # for a project whose adapter does not know its own checks: which files are a sprint's checks
    # ({task} / {task_} = the sprint's id), and the command that runs them (it must fail before
    # the build)
    "checks_first_files": [],
    "checks_first_command": [],
    # work_cards.py: one worked example from an earlier sprint in the first prompt of a building
    # session. record = chosen and noted, not shown. [] = every persona
    "work_examples": "off",
    "work_examples_personas": [],
    # progress_limits.py: a sprint goes on while it moves; standing still, or at this many building
    # sessions (0 = no ceiling), it asks the owner
    "progress_limits": False,
    "progress_ceiling_sessions": 60,
    # gate_faults.py: a Studio sync fault is repaired and the gate asked again; red rows run once
    # more, unchanged; a row that flips gets a label and an owner
    "gate_faults": False,
    "player_walk": False,
    "player_walk_every": 25,
    "player_walk_milestones": [],
    "player_walk_reset": "",
    "player_walk_minutes": 90,
    "player_walk_persona": "",
    "player_walk_reader": "",
    "pause_when_paid_models_out": False,
    # pushjob.py, tracks/pins.py, plancheck.py: the repository
    "push_chunk_mb": 1500,
    "count_pins": [],
    "plan_check": "warn",
    # slotkeep.py: the slots' copies, disks and versions
    "slot_keep_fresh_hours": 4,
    "slot_disk_alert_pct": 80,
    # v0.181.378 (slot_clean.py): an idle slot's old files, branches and history
    "slot_cleanup": True,
    "slot_history_days": 21,
    # v0.181.389: the clean-up leaves finished sprints' evidence files out of a slot's checkout
    "slot_cleanup_evidence": False,
    # v0.181.388 (slot-checkout): tool sources the owner allows on the slots
    "slot_tool_sources": [],
    # v0.181.379 (full_copy.py): the machine with the whole history has git read it again
    "full_copy_check_days": 7,
    # v0.181.414 (tracks/folders.py): the folders of finished sprints that stayed; ships off
    "clean_sprint_folders": False,
    # v0.181.355 (slot upgrade): an idle Windows slot whose scripts are behind runs its
    # installer's -Repair itself (foundry-slot upgrade); ships off
    "slot_auto_upgrade": False,
    # slotfill.py: a free slot starts ready work by itself (both switches ship off)
    "slot_auto_fill": False,
    "slot_auto_fill_minutes": 5,
    "order_deps_early": False,
    # budget_mode.py: one switch over the agent caps and the cutoffs
    "budget_mode": "normal",
    "save_claude_agents": 1,
    "save_claude_cutoff_pct": 75,
    "save_all_agents": 1,
    "save_all_cutoff_pct": 75,
    # budget_policy.py: budgets and time limits follow plan progress
    "budget_renewals_per_day": 1,
    "task_minutes_auto_extend": True,
    "preflight": True,
    "preflight_endpoints": [],
    # 2026-11-07: a track gets the official Studio MCP server (36 tools, ~20.8k tokens a
    # turn) only when one of its sprint plans names it or one of its tools
    "studio_official_mcp_on_demand": True,
    # 2026-11-07: a Blender track drops roblox-docs unless a plan names it, and a track lists only
    # the roblox-* skills its plans name (au-* skills always stay)
    "track_trim_unused_tools": True,
    # 2026-11-09: every implementer session (main checkout too) starts with the track cuts as
    # its own deny rules: unused Kilo built-ins, the official Studio server, roblox-docs
    "session_trim_unused_tools": True,
    "context_ceiling_tokens": 160000,
    # 2026-10-27: the handoff ceiling is this share of the session model's usable window
    # (Kilo limit.context - limit.output); context_ceiling_tokens when the window is unknown
    "context_ceiling_pct": 95,
    "memory_delta": True,
    "project_memory": True,
    "memory_slice_tokens": 3000,
    "memory_decisions": 8,
    # v0.181.428: which notes fit a task (memory/choice.py), and a search over the worked examples
    # and the notes for building sessions (session_search.py)
    "memory_choice": "files",
    "session_search": False,
    "memory_note_max_chars": 400,          # 2026-10-28 audit: long notes bloat every resume read
    # A1 playbook (2026-10-23): the cross-project knowledge base; both keys are
    # inert until the coordinator is started with a playbook path
    "playbook": True,
    "playbook_promote": False,
    "transcript_poll_seconds": 120,
    "generic_checks_cache": True,
    # 0.147.0: verify / closeout checks run in worker threads; the tick goes on
    "max_parallel_checks": 2,
    # 2026-10-27: 2D assets (images) come from the operator (ChatGPT) unless approved
    "media_gen_images": "ask",
    # v0.181.249: Media_Gen generate_3d_model (one picture -> a GLB) for sprints that need
    # `blender`; 'deny' keeps it off
    "media_gen_3d": "allow",
    # v0.181.256 (Victor): the local MCP servers in an OpenCode project's opencode.jsonc are
    # listed but switched off: Kilo is using them, and OpenCode must not open a second client
    "opencode_mcp_blender": False,
    "opencode_mcp_studio": False,
    "opencode_mcp_foundry_media": False,
    # v0.181.298: the OpenCode server port the coordinator connects to when the project's
    # [client] / [clients.*] url is empty (Kilo uses 4096). v0.181.303: 0 (the default) = the
    # Foundry Client's OpenCode server port, which the client passes to the coordinator it
    # starts (4120 on a new install, outside the 4097..4116 a `kilo daemon` / `kilo console`
    # with --port 0 scans; 4097 on a setup made before), else this machine's client.toml,
    # else 4097 (agent_backends.opencode_fallback_port). A project that set a port keeps it.
    "opencode_port": 0,
    # TURNAROUND_RECIPE_PLAN (D3): reference views drawn from an approved 3D sheet skip the
    # 2D decision only when the plan declares `ref_views` and this is "allow"
    "ref_views_images": "ask",
    "inline_check_wait_s": 2,
    # 2026-10-28 (E): the code review starts once done_check and the gate binding pass,
    # beside the Lune suite (dropped when the revision then fails)
    "review_beside_checks": True,
    # Team Lead tracks (2026-10-22): parallel sprints on git worktrees
    "max_agents": 1,
    # v0.181.395: a sprint that waits for its own Studio run is not counted against max_agents
    "max_agents_skip_gate_waits": False,
    "studio_idle_minutes": 10,
    "studio_track_max_minutes": 45,
    # 2026-11-13 BOT-1 / TT-1: a studio.lock whose task no longer needs it is kept while the
    # workstation Studio is in Play (a bot match outlives its session), this long at most
    "studio_lock_playtest_keep_minutes": 120,
    # 2026-10-28: a track's merge runs the scripted Studio gate ([studio_calls]) for each of
    # its covered sprints, back to back under one Studio lease (0 = studio_track_max_minutes
    # per run in the batch)
    "merge_studio_batch": True,
    "merge_studio_batch_max_minutes": 0,
    # 2026-10-30: a merge waiting this long for Studio goes before pending main sprints
    "merge_studio_priority_minutes": 20,
    # 2026-10-30: a red merge Studio batch reopens each red sprint on the main checkout as
    # a Lead repair ([lead_manager] on); off = the track only fails (the old behaviour)
    "merge_red_repair": True,
    # v0.181.373: a finished track is tested together with main before main moves (off = main
    # moves first and is checked afterwards)
    "merge_test_first": False,
    # 2026-11-02 Victor: the Studio slots are slow (software rendering, ~36 fps); sprints
    # whose Studio checks measure frames or performance run their Studio work on the
    # workstation (main, or an unbound track whose merge runs the Studio batch)
    "workstation_only_sprints": [],
    # Distributed Foundry phase b (docs/plans/DISTRIBUTED_FOUNDRY_PHASE_B.md B6): a track bound
    # to a slot with `lanes` on gets its worktree and sessions ON the slot. Off = as before
    "remote_lanes": False,
    # phase d: a lane whose slot has not answered this long gets one notice (0 = never)
    "slot_away_minutes": 30,
    # 2026-11-03 PT-3: the owner's concept-art chat drops images into an inbox folder of the
    # main checkout mid-sprint; they are the owner's deliveries, never a session's stray files
    "owner_inbox": [],
    "track_append_safe": ["docs/progress/STATE.md", "docs/progress/state/**",
                          "docs/progress/STATE_ARCHIVE*.md", "docs/MASTER_ORDER.md",
                          "docs/design/ASSET_LEDGER.md", "docs/memory/**",
                          # 2026-10-30: shared index files every sprint adds a line to; a
                          # merge conflict there goes to the Lead repair (rt/shop1 merged so)
                          "default.project.json", "tests/RegressionIndex.lua",
                          "tests/lune/specs/RegressionIndex.spec.luau",
                          "docs/progress/SPRINT_STATUS.md", "src/shared/Config/Strings.lua",
                          "tests/lib/MatchResetContract.lua", "src/shared/Net/Remotes.lua", "src/shared/Config/Ui.lua",
                          "tests/lune/specs/MatchReset.spec.luau", "tests/lune/specs/RateLimit.spec.luau", "src/shared/Config/AssetIds.lua",
                          "tests/lune/specs/AssetIds.spec.luau", "assets/models/model_ids.json", "assets/exports/ui192/upload_ids.json",
                          "docs/localization/LocalizationTable.*"],
    # self-repair sweep (foundry_coordinator/selfheal.py, 2026-10-28): what the chat watch
    # did by hand, every minute, bounded per task per day, each action a self_heal event
    "self_heal": True,
    "self_heal_max_actions_per_task_per_day": 6,
    "self_heal_dead_session_minutes": 2,
    "self_heal_stuck_case_minutes": 30,
    "self_heal_stale_lock_minutes": 10,
    "self_heal_stale_playtest_minutes": 10,
    "self_heal_unowned_pause_hours": 12,
    "self_heal_reverify_fixed": True,
    "self_heal_rerun_after_upgrade": True,
    # v0.181.391 (lead.py retry_after_upgrade, selfheal.holds): what a new release does by
    # itself to sprints that were stopped under the old one
    "retry_after_upgrade": True,
}
_SCOPE_RULE_KEYS = {"name", "path", "lines", "blocks", "json_paths_in_plan", "reason"}


def _scope_allow_rules(path: str, v) -> list:
    where = "automation.scope_auto_approve"
    if not isinstance(v, list):
        raise SettingsError(f"{path}: {where} must be a list of tables", where)
    out = []
    for i, r in enumerate(v):
        w = f"{where}[{i}]"
        if not isinstance(r, dict) or not isinstance(r.get("path"), str) or \
                not r["path"].strip():
            raise SettingsError(f"{path}: {w} needs a path", where)
        bad = sorted(set(r) - _SCOPE_RULE_KEYS)
        if bad:
            raise SettingsError(f"{path}: {w}: unknown keys {bad}", where)
        p = r["path"].replace("\\", "/").strip()
        if p.startswith(("/", "../")) or ".." in p.split("/") or ":" in p:
            raise SettingsError(f"{path}: {w}.path must be a workspace-relative glob", where)
        lines = r.get("lines") or []
        if not isinstance(lines, list) or any(not isinstance(x, str) for x in lines):
            raise SettingsError(f"{path}: {w}.lines must be a list of regexes", where)
        for x in lines:
            try:
                re.compile(x)
            except re.error as e:
                raise SettingsError(f"{path}: {w}.lines: {x!r}: {e}", where) from None
        blocks = r.get("blocks") or []
        if not isinstance(blocks, list) or any(
                not isinstance(x, str) or not re.match(r"^[A-Za-z_][\w.]*$", x) for x in blocks):
            raise SettingsError(f"{path}: {w}.blocks must be a list of identifiers", where)
        out.append({"name": str(r.get("name") or p), "path": p, "lines": list(lines),
                    "blocks": list(blocks),
                    "json_paths_in_plan": bool(r.get("json_paths_in_plan", False)),
                    "reason": str(r.get("reason") or "")})
    return out


def automation_table(path: str, raw) -> dict:
    """Validate [automation] (raises SettingsError)."""
    a = raw if raw is not None else {}
    if not isinstance(a, dict):
        raise SettingsError(f"{path}: [automation] must be a table", "automation")
    unknown = sorted(set(a) - set(AUTOMATION_DEFAULTS))
    if unknown:
        raise SettingsError(f"{path}: unknown [automation] keys {unknown}", "automation")
    out = {k: ([dict(x) if isinstance(x, dict) else x for x in v] if isinstance(v, list)
               else v) for k, v in AUTOMATION_DEFAULTS.items()}
    for k, v in a.items():
        want = type(AUTOMATION_DEFAULTS[k])
        where = f"automation.{k}"
        if k == "scope_auto_approve":
            out[k] = _scope_allow_rules(path, v)
            continue
        if want is bool and not isinstance(v, bool):
            raise SettingsError(f"{path}: {where} must be true or false", where)
        if want is int and (isinstance(v, bool) or not isinstance(v, int) or v < 0):
            raise SettingsError(f"{path}: {where} must be a non-negative integer", where)
        if want is str and not isinstance(v, str):
            raise SettingsError(f"{path}: {where} must be a string", where)
        if want is list and (not isinstance(v, list) or
                             any(not isinstance(x, str) or not x.strip() for x in v)):
            raise SettingsError(f"{path}: {where} must be a list of non-empty strings", where)
        out[k] = list(v) if isinstance(v, list) else v
    if out["opencode_port"] > 65535:                    # v0.181.303: a port, 0 = not set
        raise SettingsError(f"{path}: automation.opencode_port must be 0 or a port number "
                            f"(1-65535)", "automation.opencode_port")
    if out["helpers"] not in HELPER_MODES:
        raise SettingsError(f"{path}: automation.helpers must be one of {HELPER_MODES}",
                            "automation.helpers")
    if out["plan_check"] not in PLAN_CHECK_MODES:
        raise SettingsError(f"{path}: automation.plan_check must be one of {PLAN_CHECK_MODES}",
                            "automation.plan_check")
    if out["checks_first"] not in CHECKS_FIRST_MODES:
        raise SettingsError(f"{path}: automation.checks_first must be one of "
                            f"{CHECKS_FIRST_MODES}", "automation.checks_first")
    if out["work_examples"] not in WORK_EXAMPLE_MODES:
        raise SettingsError(f"{path}: automation.work_examples must be one of "
                            f"{WORK_EXAMPLE_MODES}", "automation.work_examples")
    if out["memory_choice"] not in MEMORY_CHOICES:
        raise SettingsError(f"{path}: automation.memory_choice must be one of {MEMORY_CHOICES}",
                            "automation.memory_choice")
    for pat in out["checks_first_files"]:
        p = str(pat).replace("\\", "/")
        if not p.strip() or p.startswith("/") or ":" in p or ".." in p.split("/") \
                or any(ord(ch) < 32 for ch in p):
            raise SettingsError(f"{path}: automation.checks_first_files holds paths inside the "
                                f"checkout (no drive, no leading /, no ..): {pat!r}",
                                "automation.checks_first_files")
    for line in out["count_pins"]:
        parts = [p.strip() for p in line.split("::")]
        bad = len(parts) not in (3, 4) or not all(parts[:3])
        if not bad:
            try:
                import re as _re
                bad = _re.compile(parts[1]).groups != 1 or bool(
                    len(parts) == 4 and parts[3] and _re.compile(parts[3]) is None)
            except _re.error:
                bad = True
        if bad:
            raise SettingsError(f"{path}: automation.count_pins: {line!r} is not `file :: regex "
                                f"with one group :: glob[ :: regex]`", "automation.count_pins")
    if out["budget_mode"] not in BUDGET_MODES:
        raise SettingsError(f"{path}: automation.budget_mode must be one of {BUDGET_MODES}",
                            "automation.budget_mode")
    if out["scope_unlisted_default"] not in SCOPE_DEFAULTS:
        raise SettingsError(f"{path}: automation.scope_unlisted_default must be one of "
                            f"{SCOPE_DEFAULTS}", "automation.scope_unlisted_default")
    return out


def _copy_defaults(d: dict) -> dict:
    return {k: (list(v) if isinstance(v, list) else v) for k, v in d.items()}


def _typed_table(name: str, raw, defaults: dict, path: str, nonempty_str: bool) -> dict:
    """Type-check a strict table against its defaults table; unknown keys refused."""
    tbl = raw if raw is not None else {}
    if not isinstance(tbl, dict):
        raise SettingsError(f"{path}: [{name}] must be a table", name)
    unknown = sorted(set(tbl) - set(defaults))
    if unknown:
        raise SettingsError(f"{path}: unknown [{name}] keys {unknown}", name)
    out = _copy_defaults(defaults)
    for k, v in tbl.items():
        want = type(defaults[k])
        where = f"{name}.{k}"
        if want is bool and not isinstance(v, bool):
            raise SettingsError(f"{path}: {where} must be true or false", where)
        if want is int and (isinstance(v, bool) or not isinstance(v, int) or v < 0):
            raise SettingsError(f"{path}: {where} must be a non-negative integer", where)
        if want is str and (not isinstance(v, str) or (nonempty_str and not v.strip())):
            raise SettingsError(f"{path}: {where} must be a "
                                f"{'non-empty ' if nonempty_str else ''}string", where)
        if want is list and (not isinstance(v, list) or
                             any(not isinstance(x, str) or not x.strip() for x in v)):
            raise SettingsError(f"{path}: {where} must be a list of non-empty strings", where)
        out[k] = list(v) if isinstance(v, list) else v
    return out


def lifecycle_table(path: str, raw) -> dict:
    return _typed_table("lifecycle", raw, LIFECYCLE_DEFAULTS, path, nonempty_str=False)


def lead_manager_table(path: str, raw) -> dict:
    out = _typed_table("lead_manager", raw, LEAD_MANAGER_DEFAULTS, path, nonempty_str=False)
    if out.get("write_access") and not (isinstance(raw, dict) and "lead_timeout_minutes" in raw):
        # a write-access lead edits, tests and commits: its unset timeout is 90 min
        out["lead_timeout_minutes"] = max(int(out["lead_timeout_minutes"]),
                                          LEAD_WRITE_TIMEOUT_MINUTES)
    if len(set(out["expected_models"])) != len(out["expected_models"]):
        raise SettingsError(f"{path}: lead_manager.expected_models has duplicates",
                            "lead_manager.expected_models")
    if not out["persona"].strip() or not out["agent"].strip() or not out["kilo_client"].strip():
        raise SettingsError(f"{path}: lead_manager.persona, agent and kilo_client are required",
                            "lead_manager.persona")
    if out["supervisor"] not in LEAD_SUPERVISOR_MODES:
        raise SettingsError(f"{path}: lead_manager.supervisor must be manual or supervisor",
                            "lead_manager.supervisor")
    if out["reviewer"] and out["reviewer"].strip().casefold() == out["persona"].strip().casefold():
        raise SettingsError(f"{path}: lead_manager.reviewer must differ from the lead persona",
                            "lead_manager.reviewer")
    if out["repair_broader_select"] not in LEAD_BROADER_SELECT_MODES:
        raise SettingsError(f"{path}: lead_manager.repair_broader_select must be affected or all",
                            "lead_manager.repair_broader_select")
    for k in ("max_diagnoses", "max_quota_calls", "max_case_minutes", "lead_timeout_minutes",
              "max_cases_per_task", "max_lead_calls_per_task", "max_upgrade_minutes",
              "max_resuming_minutes", "repair_broader_timeout_minutes"):
        if out[k] < 1:
            raise SettingsError(f"{path}: lead_manager.{k} must be at least 1",
                                f"lead_manager.{k}")
    for x in out["repair_broader_tests"]:
        x = x.strip().replace("\\", "/")
        if x.startswith(("-", "/")) or ".." in x.split("/") or ":" in x.split("::")[0]:
            raise SettingsError(f"{path}: lead_manager.repair_broader_tests: {x!r} must be a "
                                f"relative test path or id (no options)",
                                "lead_manager.repair_broader_tests")
    return out


def fast_lane_table(path: str, raw, known_lanes=KNOWN_LANES) -> dict:
    out = _typed_table("fast_lane", raw, FAST_LANE_DEFAULTS, path, nonempty_str=True)
    if any(c in t for t in out["tasks"] for c in "*?[]") or \
            len(set(out["tasks"])) != len(out["tasks"]):
        raise SettingsError(f"{path}: fast_lane.tasks needs explicit, distinct task IDs",
                            "fast_lane.tasks")
    for k in ("gate_timeout_minutes", "max_red_gates_before_handoff", "vision_parallel"):
        if out[k] < 1:
            raise SettingsError(f"{path}: fast_lane.{k} must be at least 1", f"fast_lane.{k}")
    bad = sorted(set(out["lanes"]) - set(known_lanes))
    if bad:
        raise SettingsError(f"{path}: fast_lane.lanes: unknown lanes {bad} "
                            f"(known: {', '.join(sorted(known_lanes))})", "fast_lane.lanes")
    gm = out["gate_module"].strip()
    if not (gm.endswith(".py") or re.match(r"^[A-Za-z_][\w]*(\.[A-Za-z_][\w]*)*$", gm)):
        raise SettingsError(f"{path}: fast_lane.gate_module must be a dotted module name "
                            f"(or a .py script path)", "fast_lane.gate_module")
    return out


def studio_calls_table(path: str, raw) -> dict:
    out = _typed_table("studio_calls", raw, STUDIO_CALLS_DEFAULTS, path, nonempty_str=True)
    if any(c in t for t in out["tasks"] for c in "*?[]") or \
            len(set(out["tasks"])) != len(out["tasks"]):
        raise SettingsError(f"{path}: studio_calls.tasks needs explicit, distinct task IDs",
                            "studio_calls.tasks")
    bad = sorted({x for x in out["tiers"] if x.upper() not in ("A", "B", "C")})
    if bad:
        raise SettingsError(f"{path}: studio_calls.tiers: unknown tiers {bad} (A, B, C)",
                            "studio_calls.tiers")
    out["tiers"] = [x.upper() for x in out["tiers"]]
    for k in ("call_timeout_seconds", "group_budget_minutes", "run_budget_minutes",
              "full_run_budget_minutes", "host_timeout_minutes", "failure_lines"):
        if out[k] < 1:
            raise SettingsError(f"{path}: studio_calls.{k} must be at least 1",
                                f"studio_calls.{k}")
    for k in ("runner_module", "pipeline_module"):
        m = out[k].strip()
        if not (m.endswith(".py") or re.match(r"^[A-Za-z_][\w]*(\.[A-Za-z_][\w]*)*$", m)):
            raise SettingsError(f"{path}: studio_calls.{k} must be a dotted module name "
                                f"(or a .py script path)", f"studio_calls.{k}")
    return out


# Studio slot settings: (key, type, default, description, list item type, min).
# foundry_coordinator/slots.py DEFAULTS must agree.
SLOT_FIELDS = [
    ("enabled", "bool", True, "Tracks may hold this slot.", None, None),
    ("container", "str", "", "Docker container name (e.g. studio-slot-poc).", None, None),
    ("host", "str", "", "ssh target that runs docker for this slot (e.g. studio@192.168.0.50); "
     "empty = this PC.", None, None),
    ("ssh", "list", ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new",
             "-o", "ConnectTimeout=15"],
     "The ssh command (key auth, no prompts; a new host's key is accepted on first contact).",
     "str", None),
    ("repo", "str", "/home/studio/work/AnimalUprising", "The slot's own game checkout.", None,
     None),
    ("foundry", "str", "/opt/foundry", "The Foundry the slot runs (mounted read-only).", None,
     None),
    ("path_prefix", "str", "/home/studio/.rokit/bin", "Extra PATH inside the slot.", None, None),
    ("official_mcp", "str", "/usr/local/bin/studio-mcp-official",
     "Official Studio MCP server command in the slot.", None, None),
    ("community_mcp", "str", "/usr/local/bin/robloxstudio-mcp",
     "Community Studio MCP server command in the slot.", None, None),
    ("checkout_timeout_s", "int", 600, "Seconds slot-checkout may take.", None, 30),
    ("au_push_url", "str", "", "Remote slot: the host's bare game mirror the track commit is "
     "pushed to (empty = ssh://<host>/srv/studio-slot/<Game>.git, AnimalUprising for AU). The "
     "old name of game_push_url; either works.", None, None),
    ("game_push_url", "str", "", "Remote slot: the host's bare game mirror the track commit is "
     "pushed to (v0.181.306; set, it wins over au_push_url). Empty = au_push_url, else "
     "ssh://<host>/srv/studio-slot/<Game>.git.", None, None),
    ("foundry_push_url", "str", "", "Remote slot: the host's Foundry mirror (empty = "
     "ssh://<host>/srv/studio-slot/foundry.git).", None, None),
    ("foundry_host_dir", "str", "", "Remote slot: the host folder mounted at `foundry` (empty "
     "= /srv/studio-slot/foundry).", None, None),
    ("place_id", "int", 0, "The slot's own Roblox place (0 = Studio start page). Never the "
     "workstation's test place: one edit session per place per account.", None, 0),
    ("universe_id", "int", 0, "The universe (experience) of place_id.", None, 0),
    ("rojo_never_place_ids", "list", [], "Places Rojo never auto-syncs in this slot (LIVE).",
     "int", None),
    ("secrets", "list", [], "Secret names this slot needs (Setup → Secrets); documentation for "
     "the slot key's secret names. Empty = what its key may read.", "str", None),
    ("vnc_lan", "bool", True, "Studio's desktop (noVNC) opens from the LAN at http://<slot IP>:"
     "<vnc_port>/; off = only through an ssh tunnel. Password: the SLOT_VNC_PASSWORD secret "
     "(Access → Secrets). Applies when the slot's installer runs again (New code).", None, None),
    ("vnc_port", "int", 6080, "The slot host's port for noVNC. Applies when the slot's installer "
     "runs again.", None, 1),
    # v0.181.325 (plan 8.2, D30): optional, off by default (the desktop stays open)
    ("vnc_password", "bool", False, "Require a VNC password on the slot's desktop: noVNC opens "
     "only with the SLOT_VNC_PASSWORD secret of the slot's project, and with none set the "
     "desktop stays closed. Off (the default): the desktop asks for the password only when the "
     "secret is set. Applies when the slot's installer runs again.", None, None),
    ("cpu_limit", "int", 0, "Cores the slot's container may use (0 = automatic: all but 2 with "
     "the GPU in use, else a third of the host's; at least 4). Without a GPU, Studio redraws its view in software on every core it gets, even "
     "when idle. Applied within 5 minutes by the slot host's timer; its renderer threads "
     "follow at the next container start.", None, 0),
    ("gpu", "bool", True, "Draw Studio's view on the slot host's GPU (an Intel/AMD iGPU at "
     "/dev/dri, e.g. Proxmox → the LXC → Resources → Device Passthrough /dev/dri/renderD128, "
     "mode 0666) when it has one. slot-1 on a UHD 630: ~145% CPU instead of ~1300%. Off = "
     "software drawing. Applies when the slot's installer runs again.", None, None),
    ("desktop_size", "str", "", "The slot desktop's size, e.g. 1920x1080 (empty = 2560x1440). "
     "Smaller means less software drawing; gate screenshots get this size. Applies when the "
     "slot's installer runs again.", None, None),
    # v0.181.345 (D49 W2): set by a Windows slot's installer at ready, or on Access → Machines
    ("studio_gate", "bool", False, "Windows slots: Studio gates run here, because the slot's "
     "installer ran with -StudioUser (a second, non-admin account runs Studio and its Foundry "
     "Client). Off = the slot holds lanes but gets no Studio work. A Linux slot ignores it.",
     None, None),
    # v0.181.347 (D60): set by a Windows slot's installer at ready, or on Access → Machines
    ("lanes_user", "str", "", "Windows slots: the non-admin Windows account the slot's lanes "
     "and its gate's pipeline run as (the installer's -LanesUser). The coordinator reaches it "
     "over ssh at the slot's address; the account in host is for upkeep only. Empty = the slot "
     "gets no work. A Linux slot ignores it.", None, None),
    # Distributed Foundry phase b (docs/plans/DISTRIBUTED_FOUNDRY_PHASE_B.md) ----------------
    ("lanes", "bool", False, "Lanes on this slot (Distributed Foundry, being built): the slot "
     "runs its own lane agent, Kilo and OpenCode, and the coordinator keeps one ssh tunnel to "
     "it. Off = the slot only runs Studio, as before. Turn on only for a slot whose installer "
     "set the lane agent up.", None, None),
    ("lanes_root", "str", "", "Where the slot keeps lane stores and worktrees, as its own "
     "servers see the path (empty = /srv/foundry-lanes on Linux, C:/Foundry/lanes on "
     "Windows).", None, None),
    ("lanes_secrets", "str", "", "The slot's lane secrets file (the lane agent token and the "
     "Kilo / OpenCode passwords), read over ssh when the tunnel opens (empty = "
     "/run/secrets/lane/lane.json, a tmpfs, on Linux; C:/Foundry/secrets/lane/lane.json, a "
     "folder only the slot's user can read, on Windows).", None, None),
    ("agent_port", "int", 47811, "The lane agent's port on the slot host's 127.0.0.1.", None, 1),
    ("kilo_port", "int", 4096, "The slot's Kilo server port on the slot host's 127.0.0.1.",
     None, 1),
    ("opencode_port", "int", 4097, "The slot's OpenCode server port on the slot host's "
     "127.0.0.1.", None, 1),
    # v0.181.324 (plan 8.2, D23): written by the router's slot pool, never by hand
    ("signin_id", "str", "", "Set by the router when Assign to moved the slot to another "
     "user's project: the slot is signed out and not used until the doctor sees "
     "signin_owner's Roblox account. Empty = no sign-in needed.", None, None),
    ("signin_owner", "str", "", "Set by the router: the user whose Roblox account the slot "
     "must be signed in to while signin_id is set.", None, None),
    ("roblox_user", "int", 0, "Set by the router: signin_owner's Roblox user id (0 = none "
     "set yet: the slot waits for it).", None, 0),
    ("os", "enum", "linux", "The slot machine's system: linux (Studio under Vinegar/Wine in a "
     "Docker container; setup-host.sh) or windows (Roblox's own Studio, no Docker; "
     "install/slot.ps1).", None, None),
    ("studio", "enum", "container", "How the slot runs Studio: container (the slot image, on "
     "a Linux slot) or native (Roblox's own Studio, on a Windows slot).", None, None),
]
# the slot fields that are a fixed choice (the Automation page draws them as a select)
SLOT_ENUMS = {"os": ["linux", "windows"], "studio": ["container", "native"]}
SLOT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,39}$")


def slots_table(path: str, raw) -> dict:
    slots = raw or {}
    if not isinstance(slots, dict):
        raise SettingsError(f"{path}: slots must be named tables", "slots")
    known = {k for k, *_ in SLOT_FIELDS}
    containers: dict = {}
    for sid, s in slots.items():
        where = f"slots.{sid}"
        if not SLOT_ID_RE.match(str(sid)):
            raise SettingsError(f"{path}: {where}: slot ids are letters, digits, _ and -", where)
        if not isinstance(s, dict):
            raise SettingsError(f"{path}: {where} must be a table", where)
        bad = sorted(set(s) - known)
        if bad:
            raise SettingsError(f"{path}: {where}: unknown keys {bad}", where)
        if "cpu_limit" in s and not (isinstance(s["cpu_limit"], int) and 0 <= s["cpu_limit"] <= 256):
            raise SettingsError(f"{path}: {where}.cpu_limit: 0 (auto) or a number of cores",
                                where + ".cpu_limit")
        if s.get("desktop_size") and not re.fullmatch(r"\d{3,4}x\d{3,4}", str(s["desktop_size"])):
            raise SettingsError(f"{path}: {where}.desktop_size: WIDTHxHEIGHT, e.g. 1920x1080",
                                where + ".desktop_size")
        if "os" in s and s["os"] not in ("linux", "windows"):
            raise SettingsError(f"{path}: {where}.os: linux or windows", where + ".os")
        if "studio" in s and s["studio"] not in ("container", "native"):
            raise SettingsError(f"{path}: {where}.studio: container or native", where + ".studio")
        if s.get("lanes_user") and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,19}",
                                                    str(s["lanes_user"])):
            # v0.181.347 (D60): a local Windows account name (it goes into an ssh target)
            raise SettingsError(f"{path}: {where}.lanes_user: a local Windows account name "
                                "(letters, digits, _ . -; at most 20)", where + ".lanes_user")
        if "vnc_port" in s and not (isinstance(s["vnc_port"], int) and 1 <= s["vnc_port"] <= 65535):
            raise SettingsError(f"{path}: {where}.vnc_port: a port number (1-65535)",
                                where + ".vnc_port")
        if s.get("enabled", True) is not False and not str(s.get("container") or "").strip() \
                and s.get("os") != "windows":
            raise SettingsError(f"{path}: {where}.container is required for an enabled slot",
                                where + ".container")
        if str(s.get("container") or "").strip() and not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", str(s["container"]).strip()):
            raise SettingsError(f"{path}: {where}.container: a Docker container name (letters, "
                                "digits, _ . -)", where + ".container")
        key = (str(s.get("host") or ""), str(s.get("container") or ""))
        if key[1] and key in containers:
            raise SettingsError(f"{path}: {where} and slots.{containers[key]} use the same "
                                f"container", where + ".container")
        containers[key] = sid
    return slots


def role_overrides_table(path: str, raw) -> dict:
    overrides = raw or {}
    if not isinstance(overrides, dict):
        raise SettingsError(f"{path}: role_overrides must be named tables", "role_overrides")
    assigned: set = set()
    for name, override in overrides.items():
        where = f"role_overrides.{name}"
        if not isinstance(override, dict) or set(override) - {"tasks", *PROFILE_ROLES}:
            raise SettingsError(f"{path}: {where}: unknown roles or invalid table", where)
        task_ids = override.get("tasks")
        if not isinstance(task_ids, list) or not task_ids or any(
                not isinstance(t, str) or not t or any(c in t for c in "*?[]") for t in task_ids):
            raise SettingsError(f"{path}: {where}.tasks needs explicit task IDs", where + ".tasks")
        if len(set(task_ids)) != len(task_ids) or assigned.intersection(task_ids):
            raise SettingsError(f"{path}: overlapping role override task IDs", where + ".tasks")
        assigned.update(task_ids)
        if any(not isinstance(v, str) or not v for k, v in override.items() if k != "tasks"):
            raise SettingsError(f"{path}: {where} personas must be nonempty strings", where)
    return overrides


def roles_table(path: str, raw) -> dict:
    roles = dict(raw or {})
    unknown = [r for r in roles if r not in PROFILE_ROLES]
    if unknown:
        raise SettingsError(f"{path}: unknown roles {unknown} (known: {', '.join(PROFILE_ROLES)})",
                            "roles")
    if "implementer" not in roles:
        raise SettingsError(f"{path}: roles.implementer is required", "roles.implementer")
    return roles


def walk_secrets(d: Any, where: str = "") -> list[str]:
    """Literal secrets in a profile/document (only `*_env` names are allowed)."""
    bad = []
    if isinstance(d, dict):
        for k, v in d.items():
            loc = f"{where}.{k}" if where else str(k)
            if isinstance(v, str) and str(k) in SECRET_NAME_KEYS and \
                    where.rsplit(".", 1)[-1] == "workspace":
                if v and not SECRET_NAME_RE.match(v):
                    bad.append(f"{loc} (the name of a secret on Access → Secrets, e.g. "
                               "GIT_DEPLOY_KEY, never its value)")
            elif isinstance(v, str) and SECRETY_KEY.search(str(k)) and v and \
                    not str(k).endswith("_env"):
                bad.append(f"{loc} (put the value in an environment variable and use {k}_env)")
            bad += walk_secrets(v, loc)
    elif isinstance(d, list):
        for i, v in enumerate(d):
            bad += walk_secrets(v, f"{where}[{i}]")
    elif isinstance(d, str) and SECRETY_VAL.match(d.strip()):
        bad.append(f"{where} looks like a literal secret")
    return bad


# --------------------------------------------------------------------------- field registry

@dataclass
class Field:
    key: str
    type: str
    default: Any = None
    description: str = ""
    group: str = ""
    component: str = ""
    apply: str = "live"
    scope: str = "project"
    label: str = ""
    min: Optional[float] = None
    max: Optional[float] = None
    enum: Optional[list] = None
    item_type: Optional[str] = None
    role_binding: Optional[str] = None
    locked: bool = False
    since: str = ""
    # v0.181.304: an old key read as another one ([animaluprising] studio_sync is [roblox]
    # studio_sync for AnimalUprising): still valid in a document, drawn once as `alias_of`
    alias_of: str = ""
    # v0.181.318 (plan 6, D17): only an admin changes it; a project's owner who is not an
    # admin sees it read-only (set below from ADMIN_ONLY_KEYS / ADMIN_ONLY_TABLES)
    admin_only: bool = False

    @property
    def table(self) -> str:
        return self.key.split(".", 1)[0] if "." in self.key else ""

    @property
    def name(self) -> str:
        return self.key.rsplit(".", 1)[-1]

    def to_json(self) -> dict:
        d = asdict(self)
        d["table"] = self.table
        d["name"] = self.name
        if not d["label"]:
            d["label"] = self.name.replace("_", " ").capitalize()
        return d


@dataclass
class Table:
    table: str
    label: str
    group: str
    description: str = ""
    strict: bool = False           # unknown keys are an error (else a warning)
    scope: str = "project"
    admin_only: bool = False       # v0.181.318: every key of the table (D17)

    def to_json(self) -> dict:
        return asdict(self)


GROUPS = [
    {"id": "identity", "label": "Project", "order": 10},
    {"id": "workspace", "label": "Workspace & scope", "order": 20},
    {"id": "git_hosting", "label": "Git hosting", "order": 25},
    {"id": "client", "label": "Coding client (Kilo / OpenCode)", "order": 30},
    {"id": "roles", "label": "Roles & personas", "order": 40},
    {"id": "review", "label": "Review & approval", "order": 50},
    {"id": "lead", "label": "Lead manager", "order": 60},
    {"id": "fast_lane", "label": "Fast lane, gate & vision", "order": 70},
    {"id": "helpers", "label": "Helpers & lanes", "order": 80},
    {"id": "recovery", "label": "Retry, frontier & lifecycle", "order": 90},
    {"id": "limits", "label": "Limits", "order": 100},
    {"id": "decisions", "label": "Coordinator policy (scope, decisions, helpers)",
     "order": 110},
    {"id": "git", "label": "Commit, publish & closeout", "order": 120},
    {"id": "telemetry", "label": "Telemetry & training", "order": 130},
    {"id": "router", "label": "Router backends", "order": 140},
]

TABLES = [
    Table("workspace", "Workspace", "workspace", "Where sessions may write at all."),
    Table("adapter", "Project adapter", "identity", scope="local"),
    Table("roblox", "Roblox game", "identity",
          "The Roblox kit's settings for this game (Roblox game factory plan 3.4). Empty values "
          "mean the game adapter's own default: a new game gets GAME_* names and "
          "docs/evidence/{task}; AnimalUprising keeps AU's values. AnimalUprising's old "
          "[animaluprising] keys are read as these keys."),
    Table("animaluprising", "AnimalUprising only (its AGENT_RULES.md)", "identity",
          "Kept for AnimalUprising. Its other old keys are shown under Roblox game."),
    Table("client", "Coding client", "client",
          "The agent CLI the project's sessions run on: Kilo Code (kilo serve) or OpenCode "
          "(opencode serve). More servers and per-role choice: [clients] and [client_roles]."),
    Table("clients", "More agent servers", "client",
          "Named tables, each one more Kilo or OpenCode server this project may use beside "
          "[client] (e.g. [clients.opencode]); [client_roles] says which roles run on it."),
    Table("client_roles", "Run this role on", "client",
          "Role -> the [clients] table its sessions run on (unset = [client]).", strict=True),
    Table("roles", "Role personas", "roles",
          "Foundry persona per coordinator role. lead/helper/visual-lane personas live in "
          "their own tables (role_binding)."),
    Table("role_overrides", "Per-task role overrides", "roles",
          "Named tables: explicit task ids and the personas they use instead."),
    Table("foundry", "Foundry router", "identity"),
    Table("review", "Review", "review"),
    Table("approval", "Approval", "review"),
    Table("verify", "Verification checks", "review"),
    Table("lifecycle", "Lifecycle", "recovery", strict=True),
    Table("limits", "Limits", "limits"),
    Table("commit", "Commit policy", "git"),
    Table("publish", "Publish policy", "git"),
    Table("closeout", "Closeout", "git"),
    Table("resources", "Exclusive resources", "workspace"),
    Table("helpers", "Helpers", "helpers"),
    Table("lanes", "Proactive lanes", "helpers"),
    Table("fast_lane", "Fast lane", "fast_lane", strict=True),
    Table("studio_calls", "Scripted Studio gate", "fast_lane",
          "The Studio half of a sprint gate runs as a script (STUDIO_GATE request); the session "
          "gets only the failing rows. Off by default.", strict=True),
    Table("lead_manager", "Lead manager", "lead", strict=True),
    Table("slots", "Studio slots", "fast_lane",
          "Containers running Studio + Rojo for track gates (foundry_coordinator/slots.py, "
          "contrib/studio-slot). One named table per slot. Each slot's container pulls its "
          "secrets and these settings from the router with its own slot key (Setup → Secrets)."),
    Table("frontier_primary", "Frontier primary", "recovery"),
    Table("retry_guidance", "Retry guidance", "recovery"),
    Table("automation", "Coordinator policy", "decisions",
          "Revamp B5-B13 (branch revamp/lead-scope, foundry_coordinator/automation.py): "
          "helpers on demand, subagents, scope allow-list, decision timeout, auto-heal, "
          "infrastructure retries, preflight, context ceiling, memory delta.", strict=True),
    Table("telemetry", "Telemetry", "telemetry"),
    Table("training", "Training capture", "telemetry"),
    Table("prompts", "Prompts", "client"),
    Table("artifacts", "Artifacts", "review"),
    Table("auto_queue_followups", "Auto-queued follow-ups", "limits"),
    Table("tasks", "Task source", "identity"),
    Table("config_pull", "Config pull", "identity", scope="local"),
    Table("assistant", "Operator assistant", "decisions"),
    Table("services", "Service checks", "workspace",
          "Per service-catalog entry: turn a check off, or (in project.toml, per machine) "
          "point it at another URL, host or port."),
    Table("backends", "Backend cutoffs", "router", scope="router"),
]
TABLES_BY_NAME = {t.table: t for t in TABLES}

_LM_DESC = {
    "enabled": "The lead sprint manager: last automated recovery tier before the operator.",
    "persona": "Lead persona.",
    "expected_models": ("Ordered route chain the lead persona must be served by (first = "
                        "primary). Empty = follow the lead persona's strict route chain in the "
                        "router."),
    "agent": "Kilo agent of the lead session.",
    "kilo_client": "Foundry client name of Kilo's worker key.",
    "repair_agent": "Kilo agent of a coordinator repair session (empty = client.agent).",
    "reviewer": "Independent repair reviewer persona (empty = deep reviewer, else reviewer).",
    "max_diagnoses": "Lead calls per case.",
    "max_candidates": "Repair candidates per case.",
    "max_upgrades": "Supervisor upgrades per case.",
    "max_fingerprint_repeats": "Returns of the same blocker to the lead after a deployed fix.",
    "max_case_minutes": "Case wall time (operator pause/takeover not counted).",
    "max_quota_calls": "Paid calls per case (lead, repair, review).",
    "max_cases_per_task": "Cases per task.",
    "max_lead_calls_per_task": "Lead calls per task across its cases.",
    "max_extra_attempts_per_task": "Delegated extra attempts per task.",
    "max_upgrade_minutes": "UPGRADING longer than this goes to the operator.",
    "max_resuming_minutes": "RESUMING the engine never applied goes to the operator.",
    "lead_timeout_minutes": "Lead session timeout (default 90 with write_access).",
    "extra_attempts": "Ordinary attempts a lead game assignment may use.",
    "defer_seconds": "First DEFERRED backoff (doubles, capped at 1 h).",
    "acceptance_tests": "Game test globs an assignment must declare to change.",
    "repair_broader_tests": "Broader suite of a coordinator repair.",
    "repair_broader_select": "affected = a folder in the broader suite runs only its test files "
                             "that import a changed module; all = the whole folder.",
    "repair_broader_timeout_minutes": "Time limit of a repair's broader pytest run.",
    "repair_root": "Repair worktree root (default <state_dir>/repairs).",
    "router_repo": "Router checkout for repairs (default the running package).",
    "supervisor": "manual | supervisor.",
    "full_authority": "The lead resolves routine recovery itself (operate actions).",
    "write_access": "The lead session gets full workspace access while it holds the lock.",
    "allow_local_route": "A local model may be the lead chain's last route.",
    "max_delegated_rounds": "Runaway guard per task budget round.",
    "max_extend_attempts": "Attempts one extend_budget op may grant.",
    "max_clean_paths": "Files one clean_untracked op may remove.",
}
_FL_DESC = {
    "enabled": "Fast-lane sprints: one long session verified by the studio gate runner.",
    "tasks": "Explicit task ids that run in the fast lane.",
    "gate_module": "Gate runner module (dotted name or .py path).",
    "gate_timeout_minutes": "A gate run still going after this is a red gate.",
    "max_red_gates_before_handoff": "Red gates before a local primary hands off to frontier.",
    "max_vision_rounds": "Vision CHANGES rounds before accept-with-notes.",
    "vision_batch_frames": "Frames per vision call.",
    "vision_parallel": "Revamp B3: vision batch calls in flight at once.",
    "auto_baseline": "Revamp B2: run the sprint's gate at its base commit before the first "
                     "session (pre-existing reds never block).",
    "early_review": "Revamp B4: start the code review while vision runs, once the gate is "
                    "green; review changes go into the same session.",
    "tick_checklist": "Revamp B4: the coordinator ticks plan checklist rows a green gate "
                      "verifies.",
    "lanes": "Lanes that run for fast-lane tasks.",
    "runner_outputs": "Files the runner rewrites every run (never a hygiene failure).",
    "runner_captures": "Runner capture globs (must be committed).",
}

_SC_DESC = {
    "enabled": "Scripted Studio gate: the coordinator runs the gate's Studio CALLs; the "
               "session asks with a STUDIO_GATE block and gets only failing rows.",
    "tasks": "Explicit task ids (the pilot); empty = every task of `tiers`.",
    "tiers": "Sprint tiers covered when `tasks` is empty.",
    "auto_verify": "VERIFYING runs the scripted gate for a tier A/B sprint whose gate is "
                   "missing or stale at HEAD (once per HEAD).",
    "defer_guard_suites": "Mid-build, the repair assignment asks only for the sprint's own and "
                          "red suites; stale regression guards wait for the final gate (and run "
                          "once at half-way). Closing still needs every suite fresh.",
    "runner_module": "The studio_gate runner (its `calls` mode).",
    "pipeline_module": "The pipeline (host half -> calls -> -Finish).",
    "call_timeout_seconds": "One MCP CALL.",
    "group_budget_minutes": "One suite group; a hung group becomes UNKNOWN and the run moves on.",
    "run_budget_minutes": "A whole run (any regression except full).",
    "full_run_budget_minutes": "A whole `full` run.",
    "host_timeout_minutes": "gate.ps1's host half (Lune included).",
    "stale_status_minutes": "No CALL progress this long: the run is stopped (tooling).",
    "failure_lines": "Raw failure lines per failing row in the prompt.",
    "bot_run_budget_minutes": "BOT_MATCHES: wall budget of one bot match; past it the run is "
                              "stopped, recorded as timed out, and the block goes on.",
    "bot_block_budget_minutes": "BOT_MATCHES: the most one block of bot matches may take.",
    "shared_lune_cache": "One Lune spec cache per lane on each slot (AU_LUNE_CACHE_DIR, under "
                         "the slot's home, seeded from the checkout's cache): the runner keeps "
                         "one entry per spec name, so lanes sharing a folder would overwrite "
                         "each other. Does not touch the workstation (see the next key).",
    "shared_lune_cache_workstation": "With shared_lune_cache also on: ONE shared Lune spec cache "
                         "folder (under the coordinator state folder) for the main checkout and "
                         "every lane on the workstation. Off by default: one entry per spec name, "
                         "so lanes with different trees overwrite each other.",
    "gate_preflight": "Before a workstation gate starts, check a Studio with the TEST place is "
                      "connected and no playtest runs; otherwise wait and retry (no attempt "
                      "used, no verdict). Off = start at once.",
    "outputs": "Runner files the coordinator commits after a run ({task} = task id).",
}

_AUTO_ENUMS = {"helpers": HELPER_MODES, "scope_unlisted_default": SCOPE_DEFAULTS,
               "ref_views_images": ("ask", "allow"), "budget_mode": BUDGET_MODES,
               "media_gen_3d": ("allow", "all", "deny"),
               "plan_check": PLAN_CHECK_MODES, "checks_first": CHECKS_FIRST_MODES,
               "work_examples": WORK_EXAMPLE_MODES, "memory_choice": MEMORY_CHOICES}
_AUTO_DESC = {
    "helpers": "on_demand: proactive helper lanes are off; a helper starts only when the "
               "primary asks for one and that primary consumes it. proactive: [lanes] apply.",
    "helper_git_measure": "Measure a delivered helper's use from git.",
    "helper_lane_misses": "Consecutive git-unused results that turn a lane off for the task "
                          "(0 = never).",
    "subagents_allowed": "Kilo `task` subagents a session may spawn (all others denied).",
    "scope_auto_approve": "Scope allow-list: harness lines the coordinator adds to a sprint's "
                          "file list itself. Each entry {name, path (glob, {task}), blocks[], "
                          "lines[] (regexes), json_paths_in_plan, reason}.",
    "quality_records": "Keep, per ended agent session, the model that really served it and its "
                       "tokens, and per review finding what became of it: fixed, asked again, "
                       "only documents changed, or dropped. The Quality tab shows the measures. "
                       "It changes no decision. The router is asked once per ended session.",
    "second_look": "A second reviewer judges every changed test expectation before a sprint is "
                   "approved: a lowered expected count, a removed check, another sprint's check "
                   "or shared test code changed, and each test the Lead changed or allowed. It "
                   "sees old beside new and the reason in the commit message. What it does not "
                   "accept goes back to the sprint. One model call for each such change list.",
    "second_look_persona": "The second reviewer's persona. Empty: the project's deep reviewer, "
                           "else its reviewer. Never one that wrote the sprint, and never the "
                           "Lead's; when none is left the sprint stops and asks.",
    "review_product_only": "A code review sends a sprint back only for a fault of the product, a "
                           "change outside the task or a test that proves nothing. What it says "
                           "about ticks, log lines and documents goes to the closing step as "
                           "notes. Scripts check those already.",
    "blind_review_percent": "Of 100 approved reviews, how many are reviewed once more by a "
                            "reviewer that is not told of the approval. A blocker or major "
                            "finding goes back to the sprint. The Quality tab shows how often "
                            "that happened. 0 = none.",
    "blind_review_persona": "The blind reviewer's persona. Empty: the project's own reviewer. "
                            "Never one that wrote the sprint.",
    "replay_set": "Keeps past sprints of this game whose review found a real fault, and some that "
                  "were clean, as the reviewer gets them. Automation -> Quality can then "
                  "ask two personas (or two sets of rules) the same cases and show which does "
                  "better, before you change one. Nothing starts by itself. Comparing reviewers "
                  "costs cases x times x 2 model calls, comparing builders twice that.",
    "replay_cases": "How many cases the replay set holds (3 to 100): two thirds with a known "
                    "fault, one third without.",
    "replay_runs": "How often each side answers each case in one comparison (1 to 10). One answer "
                   "says little: a model does not answer twice the same.",
    "fixed_tasks": "Keeps small steps of this game's finished sprints as test tasks that a fast test "
                   "decides. Automation -> Quality can then let a persona on the local model do them with "
                   "and without a help (worked examples, checks written first) and count how many it solves. Nothing starts by "
                   "itself, only while no sprint needs the local model, and no result switches anything. "
                   "The sprints the tasks come from are no longer shown as worked examples and are left "
                   "out of training data, for good.",
    "fixed_tasks_count": "How many test tasks are kept (12 to 100). Some fall out because a model always or "
                         "never solves them; about 24 that are left give a useful answer.",
    "fixed_tasks_times": "How often each side does each task (1 to 10). With 24 tasks, 3 times show a gain of "
                         "20 points in 3 of 4 cases and 5 times in 9 of 10; each takes hours of the local model.",
    "fixed_tasks_minutes": "How long a session may work on one test task (5 to 180 minutes). The same for both sides.",
    "fixed_tasks_attempts": "How often a session may hand in a test task (1 to 5): after a failed check it gets "
                            "the failing tests and goes on. The same for both sides.",
    "broken_lines": "After a sprint is done, this many of the lines it changed (0 = off, at most 10) "
                    "are broken one after the other in a copy, and the fast tests run on each. The "
                    "Quality tab shows how many a test noticed and lists those none did. No sprint "
                    "waits for it. It uses the coordinator's computer, only while no check runs.",
    "picture_labels": "How many past pictures you want to label (0 = off, at most 300; 100 gives a "
                      "useful number). Automation -> Pictures shows them without the picture "
                      "reviewer's answer; you say whether each looks right. The Quality tab then "
                      "shows how often the reviewer was right, per model.",
    "short_rules": "The sessions read the short rules in docs/rules/short/ in place of the long "
                   "files of the same name. A game made from kit 1.7.0 or newer has them. Compare "
                   "both with the replay set first.",
    "split_sprints_above": "Source lines (0 = off; 1000 is a good limit). Before a sprint's first "
                           "session a model reads its plan and estimates the source lines it will "
                           "add or change. Above this number the first parts become sprints of "
                           "their own (<ID>-P1, <ID>-P2, ...) and run before it; the sprint keeps "
                           "its whole plan and runs last. A plan with the line `Split: no` is "
                           "never split.",
    "split_sprints_persona": "The persona that estimates and splits. Empty: the project's deep "
                             "reviewer, else its reviewer.",
    "checks_first": "Before a code sprint is built, its first session writes the sprint's checks: "
                    "one for each acceptance line of the plan, and nothing else. The coordinator "
                    "looks whether every line has a check and a negative control is there; the "
                    "reviewer reads them once against the plan, and what it finds goes back once. "
                    "Then the build starts, told where the checks are. on: every sprint of tier A "
                    "or B (every tier but C) that has acceptance lines and has not started (not fast-lane sprints, not "
                    "sprints with a picture approval; a plan line 'Checks first: no' takes one "
                    "sprint out). trial: every second such sprint, so the two groups can be "
                    "compared later. off: as before. One more session and one more model call for "
                    "each sprint that takes part. After the checks are agreed the building session "
                    "cannot edit them with its edit tools, they are compared with the agreed text "
                    "when a session's work is verified (adding is allowed), and a session that finds one wrong asks for "
                    "a change: one more model call for each request, and for one that is "
                    "agreed a short checks session and one more building session. What 'done' asks: "
                    "on: each acceptance line that an agreed check names needs that check's pass at "
                    "the commit under review; missing, failed or passed at another commit sends the "
                    "sprint back, also after a repair, and the reviewer is told how the checks came "
                    "out. A pass that the gate carried over counts as the gate counts it. A check that "
                    "cannot be run is no pass: you are asked on the page who judges it. trial: "
                    "the same is looked at and shown on the sprint's page, and nothing is held back. On and trial: files that the check "
                    "command itself leaves in the checkout can stop the sprint until you settled them.",
    "checks_first_persona": "Who reads a sprint's checks before the build. Empty: the project's "
                            "reviewer. Never the persona that wrote them.",
    "checks_first_files": "For 'Checks first': the files that are a sprint's checks, as patterns; "
                          "{task} is the sprint's id, {task_} the id with _ in place of every "
                          "character that is not a letter or a digit. The checks session may edit "
                          "these and nothing else, and they count as the sprint's own files for "
                          "the rest of the sprint. A Roblox game knows its own (the sprint's check "
                          "file, the Lune specs its plan lists by name, the test index); what you "
                          "put here is added.",
    "checks_first_command": "For 'Checks first' in a project that is not a Roblox game: the command "
                            "that runs a sprint's new checks, one argument per line ({python}, "
                            "{task}). It is run before the build, once for each commit of the checks "
                            "session that the coordinator's own look found in order, and must "
                            "fail then: any exit code but 0 counts as failing. "
                            "It has 15 minutes. Empty: the new checks are not run before the "
                            "build. With 'Checks first' on it is run again at the commit that goes to "
                            "the review, and must end with exit code 0 there; empty: nothing can run "
                            "the agreed checks, and you are asked once for the project who judges them.",
    "work_examples": "A building session gets one worked example from an earlier sprint of this "
                     "project in its first prompt: the goal, the files that changed together, a "
                     "piece of the approved code, what the review sent back about it and what "
                     "proved it, at most 2,000 characters. Facts from the records and from git, no "
                     "model. It is chosen by the code files both sprints touch (for assets also by "
                     "folder); nothing near enough: no example. Every building and repairing session "
                     "of a sprint gets the same one. A closing session gets one line instead: where "
                     "an accepted summary of the same kind is. on: shown; the router then leaves its "
                     "own past work out of these sessions. record: chosen and noted on the sprint's "
                     "page, not shown to the session. off: as before. Needs the grades of the "
                     "finished sprints (Logs, Training, Finished work).",
    "work_examples_personas": "For 'Work examples': only for sprints whose implementer is one of "
                              "these personas, one per line. Empty: every persona.",
    "picture_review_ends": "Before a sprint with a picture approval starts, the reviewer writes what "
                           "the pictures must show. Round 1 fixes that list and what it finds; the "
                           "next look checks only the list and what the fix broke. After two fix "
                           "rounds the rest goes to you as pictures with yes or no, and the sprint "
                           "closes meanwhile. A sprint of several models has its first one looked at "
                           "before the others are made. It replaces visual_rounds_max and "
                           "max_vision_rounds.",
    "progress_limits": "A sprint goes on while it makes progress: a new commit, a plan step, a gate row "
                       "that passes now, a closed review finding. When nothing moves, the self-repair "
                       "and the Lead get it first, then it asks you to let it go on or to stop it. "
                       "At progress_ceiling_sessions it asks you at once. Only you can answer. When "
                       "the same gate row fails twice, its session is told what was tried and to "
                       "prove the cause first. It replaces budget_renewals_per_day and the daily limit on extra minutes. It needs "
                       "[lifecycle] obligations.",
    "progress_ceiling_sessions": "Building sessions after which a sprint asks you even when it still "
                                 "makes progress, with progress_limits on. \"Go on\" gives it that many "
                                 "again. 0 = no such limit.",
    "gate_faults": "A fault of the tools is not a fault of the game. When Studio's scripts were not "
                   "the sprint's, it is repaired and the gate starts again, twice at most, before the "
                   "sprint stops. A Studio gate with one to 8 red rows runs those rows once more, "
                   "unchanged, before anyone works on them; the second result counts. A row that was "
                   "red and passes at the same code is labelled with the sprint it belongs to and "
                   "listed under Quality until it passed ten runs in a row (three after its check "
                   "was changed).",
    "player_walk": "A model plays the game like a new player, from an empty profile, on a desktop and "
                   "on a phone-sized screen, one step of a list after the other. A step works only "
                   "when a second reader of the pictures agrees. The list is on the Player walk tab; "
                   "building sessions never see it. A walk uses Studio and the main checkout, so "
                   "main sprints and merges wait for it. It needs player_walk_reset.",
    "player_walk_every": "Finished sprints between two walks (0 = only before a milestone and when "
                         "asked for).",
    "player_walk_milestones": "Sprints (ids, or patterns such as REL-*) that start only after a "
                              "walk that left no Critical or High step broken or not reached.",
    "player_walk_reset": "The game's Luau file, in its repository, that empties the test player's "
                         "saved profile. It runs in Studio's Edit mode before each play session and "
                         "answers PROFILE EMPTY. Without it no walk runs.",
    "player_walk_minutes": "Play time of one walk at most; steps left over count as not reached.",
    "player_walk_persona": "The persona that plays. Empty: the visual reviewer's. Every model behind "
                           "it must see pictures.",
    "player_walk_reader": "The second reader's persona. Empty: another persona of the project that "
                          "sees pictures, else the player's.",
    "auto_commit_task_files": "Tool-written task files ({task} = sprint id) the coordinator "
                              "commits itself when a sprint reaches verification.",
    "merge_window": "A lane merge waiting for a quiet main checkout is timed from when it "
                    "started waiting (not from its last change), takes the main line's next "
                    "session boundary after merge_window_minutes, and holds it at most "
                    "merge_window_hold_max_minutes. Off: the landing drain as before.",
    "merge_window_minutes": "With merge_window: how long a lane merge waits in stage wait "
                            "before the main line yields to it at its next session boundary.",
    "merge_window_hold_max_minutes": "With merge_window: the longest the main line yields to "
                                     "one lane merge; then it goes on and one notice says why "
                                     "the merge did not start.",
    "merge_window_cooldown_minutes": "With merge_window: after an expired hold, how long "
                                     "before the same lane may hold the main line again.",
    "standing_budget_orders": "Standing orders of kind standing_budget may be given and act: "
                              "a named sprint out of sessions, attempts or minutes that made "
                              "progress since the order's last grant (a plan step ticked or a "
                              "scripted Studio gate PASS) gets its budget back or more minutes, "
                              "before the stop, within the order's per-day and total caps.",
    "planned_lanes": "Lane plans (tracks plan) start by themselves on a free slot once every "
                     "sprint they wait for is COMPLETE and merged and their plans are on the "
                     "project branch. Off: the board only says what would start.",
    "merge_red_repair_slot": "With merge_red_repair: the reopened sprints of a red merge "
                             "Studio batch go on a repair lane on a free slot instead of the "
                             "main line, unless workstation-only, no slot or seat is free, or "
                             "their plans share a file with other open work.",
    "lane_drift_check": "Every lane_drift_every_minutes a running lane is trial-merged with the "
                        "project branch (git merge-tree, no ref changes); conflicts outside "
                        "memory, union files and count pins queue a next-session note to merge "
                        "the branch early.",
    "lane_drift_every_minutes": "With lane_drift_check: how often each running lane is "
                                "trial-merged.",
    "lane_drift_min_behind": "With lane_drift_check: commits the project branch must be ahead "
                             "of the lane before a trial merge runs.",
    "landing_drain_minutes": "A finished track's merge or a prep-queue landing that has waited "
                             "this many minutes for a quiet main checkout stops new main-sprint "
                             "sessions from starting until it lands (0 = never drain). Back-to-"
                             "back main sprints otherwise starve merges and landings. A main "
                             "sprint that only has to close does so first when a merge waits.",
    "reword_commits": "Before verification, rewrite the sprint's unpushed commits that lack its "
                      "id prefix. Off: an unprefixed commit is an advisory note. Rewording "
                      "rewrites the main checkout's history and orphans branches cut from it "
                      "(prep landings, tracks).",
    "main_one_sprint_at_a_time": "Once a main-checkout sprint has started, other main-checkout "
                                 "sprints wait until it is complete, blocked or paused (parallel "
                                 "tracks are not affected). Interleaving sprints in one checkout "
                                 "staled each other's captures, gates and scope checks.",
    "track_fixes_first": "On a track, a sprint sent back by review (changes required) goes before a new sprint of that track starts. Off: the next sprint may start while an earlier one waits for its fix round.",
    "scope_unlisted_default": "A sprint asks for a file that is not in its list and not on the allow-list. "
                              "approve: it gets the file at once, without a question; the sprint's page "
                              "lists it. deny: you are asked, and the answer is no when the time is up. "
                              "Secrets, git's own files, hooks and the agents' settings are never given. "
                              "Keys, sign-in files, editor and tool settings and build workflows are "
                              "always a question, and the answer is no when the time is up. "
                              "A pattern is given at once only for pictures and reports in a named folder "
                              "below the evidence or progress folder; any other pattern, or a whole "
                              "folder, is always a question.",
    "decision_timeout_minutes": "Product decisions apply their recommended option after this "
                                "long (0 = wait for the operator).",
    "self_repair": "Automation decisions (tooling, budget, infra, repeated findings) self-repair "
                   "at their timeout instead of parking the sprint: a policy budget extension, "
                   "a lead repair, a different-approach session, then the frontier implementer. "
                   "Off = park as before.",
    "self_repair_max_attempts_per_day": "Policy extensions of the attempt budget per task per "
                                        "day (rolling 24 h).",
    "self_repair_max_reviews_per_day": "Policy extensions of the review budget per task per day "
                                       "(e.g. +1 review for a verified head never reviewed).",
    "self_repair_max_sessions_per_day": "Policy extensions of the session budget per task per "
                                        "day.",
    "self_repair_max_retries_per_day": "Backoff retries of a tooling / infrastructure decision "
                                       "per task per day before it parks quietly.",
    "self_repair_retry_minutes": "First backoff of a tooling retry (doubles with each retry).",
    "self_repair_frontier": "The last self-repair step for repeated findings is one session "
                            "on the [frontier_primary] persona.",
    "no_progress_sessions": "Sessions in a row with no progress before a no-progress decision.",
    "auto_heal_retries": "Deterministic re-runs of a tooling/infra stop before a lead case.",
    "lead_hard_max_calls": "Absolute lead calls per task (delegation never raises it).",
    "lead_report_repairs": "Invalid lead reports sent back into the same session.",
    "infra_retry_max": "Infrastructure failures retried free per task run.",
    "infra_backoff_seconds": "First infra retry delay (doubles, capped at 15 min).",
    "budget_renewals_per_day": "A sprint that runs out of sessions, attempts or review "
                               "calls gets its budget back by itself this many times a day, "
                               "but only if a plan step was ticked since its last renewal; "
                               "each renewal is reported. With no step ticked, or the day's "
                               "renewals used, the stop goes to the Lead and then to you as "
                               "before. 0 = never renew.",
    "task_minutes_auto_extend": "A sprint over max_task_minutes that ticked a plan step "
                                "since its last extension gets more minutes of its own: what "
                                "its open steps need at its own pace, at most the limit again "
                                "per day. The extra belongs to that sprint and ends with it; "
                                "the limit here is not changed. Off = it stops and asks, with "
                                "the suggested amount.",
    "push_chunk_mb": "A closeout push that would send more than this (MB on disk) is sent "
                     "in chunks through foundry-push/* staging branches, in the background, "
                     "and the staging branches are deleted afterwards. Also used after a "
                     "plain push the remote refused for its size. 0 = never chunk.",
    "count_pins": "Tests that pin a count, one per line: `file :: regex with one group (the "
                  "number) :: glob of the counted files[ :: regex a counted file must "
                  "contain]`. After a lane is rebased each pin is set to the real count, "
                  "and a merge conflict that is only about such a count resolves itself. "
                  "Empty = the project's built-in list, if it has one.",
    "plan_check": "Before a sprint's session starts its plan is checked: every repo path "
                  "it names exists, every sprint its Depends on names exists, and its run "
                  "table agrees with its run steps and JSON blocks. warn = the findings "
                  "are an event and the sprint starts; block = the sprint stops with the "
                  "findings (once per plan version); off = no check.",
    "slot_keep_fresh_hours": "While a remote Studio slot is idle (no lane bound, its lock "
                             "free), the main branch is pushed to its bare copy this often, "
                             "in the background, so a lane's first push only sends what the "
                             "lane added. 0 = never.",
    "slot_disk_alert_pct": "Alert (once a day per slot) when a Studio slot's disk is this "
                           "full. Read every ten minutes in the background. 0 = no alert.",
    "slot_cleanup": "An idle remote Studio slot is cleaned up by itself, once a day and after a "
                    "sprint on it ended: its changed files and its own commits are saved on "
                    "this machine and checked there, then finished branches, old evidence, "
                    "scratch files and history older than slot_history_days are removed from "
                    "the slot. Nothing is removed from this machine or from the project's git server. A step that fails ends "
                    "it, leaves the slot usable and is told on the status board. Off = nothing "
                    "is removed.",
    "slot_tool_sources": "Tool sources (owner/repo, as rokit.toml writes them, e.g. "
                         "lune-org/lune) a slot may install from beside the ones it has used. A "
                         "slot installs the tools the game's rokit.toml pins by itself, at any "
                         "version, when it has installed from that source before or the commit "
                         "it stands on names it. A tool from a new source stops the slot's "
                         "checkout (the gate says which source) until you add the source here. "
                         "An entry that is not owner/repo is ignored.",
    "slot_cleanup_evidence": "On: the slot clean-up also leaves the files under docs/evidence "
                             "of finished sprints out of a slot's checkout (they stay in git; an "
                             "open sprint's own folder stays on the disk). This saves the most "
                             "disk, and a check that reads another sprint's evidence, or a "
                             "shared folder under docs/evidence, does not find it on the slot. "
                             "Off (the default): every file stays, and Studio's checkout, when "
                             "it was thinned before, is made whole again at the next gate or "
                             "clean-up. The Blender checkouts stay as they are found.",
    "slot_history_days": "How many days of history a slot keeps when slot_cleanup shortens it "
                         "(at least 1), and how much a new slot starts with. Never less than "
                         "back to the start of every open sprint. The slot's disk needs room for the new copy beside the old "
                         "one; with less, the history stays and the board says so.",
    "full_copy_check_days": "Every so many days git reads the whole history of the game on a "
                            "workstation that holds all of it (the one that runs the project, or "
                            "one on standby) and checks every file in it, in the background at "
                            "the lowest priority. Fleet shows the result. Other machines may hold "
                            "recent history only, so such a copy must be sound. 0 = never, except "
                            "the one check that makes a copy count as whole after it was fetched "
                            "whole later.",
    "clean_sprint_folders": "Remove the folders of finished sprints that stayed in the game's .tracks folder on "
                            "this machine (a sprint that is merged loses its folder at once; this is for one that was "
                            "stopped, or whose folder could not be removed then; a failed one stays). Only when the sprint is complete and "
                            "the main branch holds all of its commits, git finds nothing in the folder that it does "
                            "not hold, no link in it leads outside and no program uses it. One at a time, never "
                            "during a merge. The branch stays. The router lists them first (Logs, Storage): which "
                            "would go, and why the others stay. Empty folders there go too. Off = nothing is removed.",
    "slot_auto_upgrade": "A remote Windows slot whose scripts are older than this "
                         "coordinator needs upgrades itself while it is idle: the upkeep runs "
                         "`foundry-slot upgrade` as its administrator, which runs the slot's "
                         "own install\\slot.ps1 -Repair as a task there (the router's release). "
                         "At most once in 6 hours per slot and release (24 hours after a failed "
                         "one); a failure is a notice to the Lead. Never while a track, a lock, "
                         "a reseed or lane-keys holds the slot. Only slots whose scripts are "
                         "v0.181.355 or newer can. Off = the board and Fleet only say to run "
                         "install\\slot.ps1 -Repair by hand.",
    "slot_auto_fill": "A free Studio slot starts work by itself: the next approved sprint "
                      "that never started and whose dependencies are complete, or a "
                      "started sprint that waits READY behind the main checkout, on a lane "
                      "bound to the slot. Never a workstation-only sprint, never one whose "
                      "plan shares a file with another open sprint, never over max_agents. "
                      "Off = the status board only says what would start.",
    "slot_auto_fill_minutes": "A slot must have been free this long before slot_auto_fill "
                              "starts something on it.",
    "order_deps_early": "With slot_auto_fill: when nothing else is ready for a free slot, a "
                        "sprint may start before a dependency its plan marks as order-only "
                        "(\"Depends on: FIN-5 (order)\"), if the two plans share no file. "
                        "The dependency is removed from its queue entry and that is logged.",
    "budget_mode": "One switch for how hard the sprints lean on the paid models. normal: "
                   "the caps and cutoffs apply as set. save_claude: at most "
                   "save_claude_agents Claude sprint sessions at once, and Claude's usage "
                   "cutoff is at most save_claude_cutoff_pct. save_all: the same, plus at "
                   "most save_all_agents sprints at once and every other paid model's "
                   "cutoff at most save_all_cutoff_pct. Nothing is rewritten: back to "
                   "normal restores everything. The order of a persona's routes is not "
                   "changed: past a cutoff the work goes to the next route.",
    "save_claude_agents": "Budget modes save_claude and save_all: Claude sprint sessions "
                          "that run at once (whether or not resources.claude_agents is set).",
    "save_claude_cutoff_pct": "Budget modes save_claude and save_all: the highest usage "
                              "cutoff Claude's backend gets in the router while the mode "
                              "is on (the lower of this and the value under Router "
                              "settings; chat is held to it too). 0 = leave the cutoff.",
    "save_all_agents": "Budget mode save_all: sprints that run at once (instead of "
                       "max_agents, never more than it).",
    "save_all_cutoff_pct": "Budget mode save_all: the highest usage cutoff every other "
                           "backend with a cutoff under Router settings gets while the "
                           "mode is on. 0 = leave the cutoffs.",
    "served_model_alert": "Alert when a working sprint session is served by a route that is "
                          "not the first of its persona (for example a Sonnet sprint on the "
                          "local model), with which route it is and what the router says "
                          "about the routes above it. One alert per session and route.",
    "pause_when_paid_models_out": "When every paid model of a sprint's persona is at its "
                                  "cutoff (or its account is unavailable), the sprint waits "
                                  "for the earliest reset the router reports instead of "
                                  "running on the local model. Sprints whose persona starts "
                                  "on the local model are not affected. Off = they fall "
                                  "through to the local model as before.",
    "kilo_restart_drain_minutes": "While the Foundry Client has a Kilo restart pending for "
                                  "a safe point (memory over its limit, a config reload), no "
                                  "new session starts, for at most this long, so the running "
                                  "sessions end and the restart happens. 0 = never hold "
                                  "starts.",
    "infra_wait_notice_minutes": "A sprint that stopped because Studio (with the TEST place) "
                                 "or the router is down waits until it is back: checked "
                                 "every minute, nothing restarted, no attempt, session or "
                                 "Lead call used. After this many minutes of one outage, "
                                 "one alert names it and every sprint waiting on it. 0 = no "
                                 "alert (the wait itself stays).",
    "preflight": "Check Kilo / Rojo / Studio MCP / local model before a session starts.",
    "preflight_endpoints": "Extra endpoints the preflight probes (name=url; tcp:// or http(s)://).",
    "studio_official_mcp_on_demand": "A track with the studio need gets the official Roblox_Studio "
                                     "MCP server only when one of its sprint plans names it or one "
                                     "of its tools (saves ~20k tokens a turn). Off: always on.",
    "track_trim_unused_tools": "A Blender track turns roblox-docs off unless a plan names it, and "
                               "a track lists only the roblox-* skills its plans name (the au-* "
                               "skills always stay). Off: every server and skill listed.",
    "session_trim_unused_tools": "Every implementer session, on the main checkout and on "
                                 "tracks, starts with unused Kilo built-ins denied, the official "
                                 "Roblox_Studio tools denied unless its plan or a preloaded skill "
                                 "names them, and roblox-docs denied for a Blender sprint that does "
                                 "not name it. Kilo then leaves them out of the tool list. Off: the "
                                 "session sees every tool its kilo.jsonc allows.",
    "context_ceiling_tokens": "A session over this context hands off to a fresh one (0 = off). "
                              "Used when the session model's window is unknown.",
    "context_ceiling_pct": "Hand off at this percentage of the session model's usable window "
                             "(Kilo context minus output reserve); 0 = use "
                             "context_ceiling_tokens.",
    "memory_delta": "Send operator notes / memory once per session, then only changes.",
    "project_memory": "Project memory (docs/memory in the repo): slices in prompts, MEMORY_NOTE "
                      "report lines committed by the coordinator.",
    "memory_slice_tokens": "Token budget of the memory slice an implementer prompt gets (lead and "
                           "review prompts get half).",
    "memory_decisions": "Most recent DECISIONS.md entries every slice includes.",
    "memory_choice": "How the notes for a session's first prompt are chosen, beside the sprint's own "
                     "notes and the newest decisions. files: by the files the sprint may change, as "
                     "before. words_files: by the words of the sprint's title, goal and plan too, a "
                     "rare word or file counting more than a common one, and of equals the newer note. "
                     "The prompt does not get longer. A session keeps the notes it was given first.",
    "session_search": "A building, repairing or closing session can search this project's worked "
                      "examples and notes itself: at most three short answers with their source, and "
                      "whether their files changed since. Foundry writes the search into the project's "
                      "Kilo or OpenCode config and denies it to every other agent there; it works from "
                      "the next reload on, for new sessions on this computer (not for lanes on another "
                      "one). The Memory page shows whether it is in place. Off: taken out again.",
    "memory_note_max_chars": "Longest MEMORY_NOTE text a session may record.",
    "playbook": "Cross-project playbook slices in this project's prompts (inert without a "
                "configured playbook path: --playbook / $FOUNDRY_PLAYBOOK).",
    "playbook_promote": "Promotion pipeline: a twice-repaired failure signature or a thrice-"
                        "repeated operator instruction drafts a playbook entry and opens a "
                        "low-priority decision. Off until the operator enables it.",
    "transcript_poll_seconds": "Lane transcript ingest interval.",
    "generic_checks_cache": "Reuse per-tick coordinator checks while HEAD and the tree are "
                            "unchanged.",
    "media_gen_images": "A sprint that needs 2D image assets: 'ask' (default) holds it with a "
                        "decision for the operator (provide the assets, e.g. from ChatGPT, use "
                        "Media_Gen's image tools, or hold); 'allow' gives it Media_Gen's image "
                        "tools; 'deny' starts it without them.",
    "opencode_mcp_blender": "OpenCode projects: let OpenCode sessions start the Blender MCP "
                            "server (blender-mcp). Off (default): opencode.jsonc lists it "
                            "switched off, so an OpenCode session never opens a second client "
                            "to the Blender that Kilo is using. On: it is on in the project's "
                            "opencode.jsonc, and a track's copy follows the track's needs like "
                            "Kilo's. Kilo projects are not affected.",
    "opencode_mcp_studio": "OpenCode projects: let OpenCode sessions start the Roblox Studio MCP "
                           "servers (Roblox_Studio, robloxstudio-mcp). Off (default): listed "
                           "switched off, so Kilo keeps the only Studio client. Kilo projects "
                           "are not affected.",
    "opencode_port": "OpenCode projects: the OpenCode server port the coordinator connects "
                     "to (http://127.0.0.1:<port>) when the project's client url is empty. "
                     "0 (default) = the Foundry Client's OpenCode server port, which the "
                     "client hands to the coordinator it starts: 4120 on a new install, 4097 "
                     "on one set up before v0.181.303 (a coordinator not started by the "
                     "Foundry Client reads this machine's client settings file, and uses 4097 "
                     "only without one). Set a port only when the OpenCode server is not the "
                     "Foundry Client's. Read when the coordinator starts: a change here, or to "
                     "the client's OpenCode port, takes effect after the coordinator restarts. "
                     "A Kilo "
                     "daemon or Kilo console started with --port 0 takes the first free port "
                     "of 4097-4116, so a port outside that range avoids the clash.",
    "opencode_mcp_foundry_media": "OpenCode projects: let OpenCode sessions start the "
                                  "foundry-media MCP server (ChatGPT images through the "
                                  "router). Off (default): listed switched off. Kilo projects "
                                  "are not affected.",
    "media_gen_3d": "A sprint that needs `blender` (3D assets): 'allow' (default) gives its "
                    "implementer Media_Gen's generate_3d_model (one picture of one object or "
                    "character -> a textured GLB, library 'game', 10-25 min a model) and the "
                    "job tools, with a brief on saving the GLB and its provenance; 'all' "
                    "also gives check_3d_model, preview_3d_model, convert_3d_model (FBX, quad "
                    "remesh), rig_3d_model (auto or R15), build_vehicle and generate_texture; "
                    "'deny' starts it without them.",
    "ref_views_images": "Reference views drawn from an already-approved 3D concept sheet (the foundry-images turnaround recipe; the plan lists `ref_views` in its ## Needs): 'ask' (default) holds the sprint for the 2D decision like any images; 'allow' is the owner's standing OK (D3): such a sprint starts with the image tools, for reference views only (icons, UI art and textures still ask). media_gen_images = 'deny' still wins.",
    "max_parallel_checks": "Verify / closeout check runs (done_check, Lune, project suites) "
                           "that run at once in the background; the coordinator keeps "
                           "starting and steering other sprints meanwhile.",
    "inline_check_wait_s": "Seconds a tick waits for a check run before leaving it in the "
                           "background (quick checks still finish within the tick).",
    "review_beside_checks": "Start a sprint's code review as soon as its quick checks "
                            "(done_check, the gate binding) pass, while the Lune suite still "
                            "runs; a revision that then fails its checks drops that review "
                            "and is reviewed again later.",
    "max_agents": "Sprints running at once across the main checkout and parallel tracks "
                  "(the main sprint always counts first; 1 = no parallel tracks). 2 lets "
                  "one Studio-free track sprint (a git worktree, no Studio or Rojo) run "
                  "beside the main sprint; its Studio checks run at merge time in the "
                  "main checkout. Live; a profile value wins over an older chat/CLI value "
                  "set while the profile said something else.",
    "max_agents_skip_gate_waits": "How sprints are counted against max_agents. Off: a sprint "
                                  "that waits for the Studio run it asked for is counted like "
                                  "any other, so its seat stays taken while it waits. On: "
                                  "it is not counted while it waits, and another sprint may "
                                  "start in the meantime. When the run is back the first "
                                  "sprint goes on at once, so for a while more sprints than "
                                  "max_agents can be at work. Changing this stops nothing that "
                                  "is at work, but no sprint's session takes a new seat, neither "
                                  "a new sprint's nor the next one of a sprint already begun, until the count "
                                  "is under max_agents again. The limits on Claude sessions, "
                                  "on the GPU and of the router's agent assignments are the "
                                  "same either way.",
    "studio_idle_minutes": "A track's merge gate may take Studio only after the main sprint "
                           "has not used it for this long.",
    "studio_track_max_minutes": "Longest Studio lease of a track's merge gate (one run; never "
                                "interrupted mid-run).",
    "studio_lock_playtest_keep_minutes": "A studio.lock the coordinator would release (its "
                                         "task has no session that holds Studio) is kept "
                                         "while the workstation Studio is in Play, for this "
                                         "long at most; then it is released as before "
                                         "(0 = never kept).",
    "merge_studio_batch": "When a track merges, run the scripted Studio gate ([studio_calls]) "
                          "in the main checkout for each of its sprints that [studio_calls] "
                          "covers that has suites of its own, in order, then ONE full "
                          "regression for the sprints that have none, back to back under one "
                          "Studio lease, after the "
                          "project's checks pass (assets are built first, Studio-tested once "
                          "at the end). A failing sprint fails the merge with that sprint and "
                          "its rows named; a tooling error retries. Off: today's merge gate.",
    "merge_studio_batch_max_minutes": "Studio lease bound of a track's merge Studio batch "
                                      "(0 = studio_track_max_minutes for each run in the "
                                      "batch). Never interrupted mid-run; an overrun is noted.",
    "merge_studio_priority_minutes": "A track merge that has waited this many minutes for "
                                     "Studio goes before pending main-checkout sprints.",
    "merge_red_repair": "When a track merge's Studio check is red, the Lead reopens each red "
                        "sprint on the main checkout with the failing rows as its assignment.",
    "merge_test_first": "A finished track is tested before the main branch moves: the main "
                        "checkout holds the merged code on a branch merge-check/<track> while "
                        "the merge gate and the Studio batch run, and main moves to it when they "
                        "are green. A red check never reaches main: its sprints are opened again "
                        "on the track (merge_red_repair), three rounds at most. Main sprints wait "
                        "while a check runs, as they do now.",
    "slot_away_minutes": "A lane on a slot whose slot has not answered for this many minutes "
                         "gets one notice naming its last commit here. Nothing is moved by "
                         "itself (0 = no notice).",
    "remote_lanes": "Lanes on slots (Distributed Foundry, being built): a track started with "
                    "--slot on a slot whose `lanes` setting is on keeps its worktree, coding "
                    "sessions and checks on that slot; the coordinator fetches its commits "
                    "back. Off = every worktree is on this machine, as before. Until phase d "
                    "such a lane is not merged into the main branch, and it has no Studio.",
    "workstation_only_sprints": "Sprint ids (globs, e.g. AS-V*) whose Studio checks measure "
                                "frames or performance: never placed on a track bound to a "
                                "Studio slot (the slots render in software, ~36 fps). They run "
                                "on main or on an unbound track (Studio checked at its merge).",
    "owner_inbox": "Folders (globs, e.g. assets/source/incoming/**) where the owner drops "
                   "deliveries (concept art, references) into the main checkout at any time. "
                   "New uncommitted files there are never counted against a running sprint.",
    "track_append_safe": "Shared files two sprints may both change without being serial "
                         "(append-only ledgers the rebase merges row by row).",
    "self_heal": "Self-repair sweep (every minute): ends dead sessions, cancels stuck Lead "
                 "cases, re-verifies blocks a newer release fixed, releases stale locks, "
                 "resumes expired or ownerless holds. Each action is a self_heal event in "
                 "the digest.",
    "self_heal_max_actions_per_task_per_day": "Most self-repair actions per task in 24 h; "
                                              "past it the task is left as it is, with a "
                                              "digest entry.",
    "self_heal_dead_session_minutes": "A session Kilo reports missing or ended with an error "
                                      "for this long, while the coordinator still records "
                                      "it as running, is ended (an implementer gets a free "
                                      "retry; a Lead call is cancelled and the Lead starts a "
                                      "new one).",
    "self_heal_stuck_case_minutes": "A Lead case with no live call and no progress for this "
                                    "long is cancelled with a note.",
    "self_heal_stale_lock_minutes": "A lock (coordinator workspace/session lock, gate runner "
                                    "lock, studio_gate studio.lock) older than this whose "
                                    "holder has no live session, check or run is released.",
    "self_heal_stale_playtest_minutes": "The workstation's Studio in Play this long with "
                                        "nothing behind it (no gate runner, studio.lock, "
                                        "session Studio call, track lease, queued run or "
                                        "owner reservation) has its playtest stopped; the "
                                        "outcome is logged, and a playtest that will not "
                                        "stop raises one alert. 0 = never stop one.",
    "self_heal_unowned_pause_hours": "A task paused with no hold owner for this long gets "
                                     "one operator notice (alert class pause_forgotten); it "
                                     "is never resumed automatically.",
    "self_heal_reverify_fixed": "A BLOCKED task whose blocker a newer running release fixes "
                                "(selfheal.FIXED_SIGNATURES) is re-verified once, with no "
                                "attempt charged.",
    "retry_after_upgrade": "When a new release starts running: a blocked sprint whose open "
                           "Lead case is of the class coordinator has that case cancelled and "
                           "is tried once on the new code, and a sprint the crash guard held "
                           "under the old release goes on. Off: neither is done; the case "
                           "takes its usual route, and the held sprint waits until you resume "
                           "it. Neither is done while the project is paused; both are when it "
                           "goes on. self_heal_rerun_after_upgrade and "
                           "self_heal_reverify_fixed are other rules with switches of their "
                           "own.",
    "self_heal_rerun_after_upgrade": "When a new release starts running, a sprint that was "
                                     "stopped by tooling under the older one (a tooling stop "
                                     "class, or the review refusing a diff it could not fit) "
                                     "gets one free run on the new code: once per release, at "
                                     "most every six hours, never while a decision of yours is "
                                     "open. Budget and time stops are not re-run.",
}

C = "coordinator"
F = Field
FIELDS: list[Field] = [
    # identity -----------------------------------------------------------------
    F("schema_version", "int", PROFILE_SCHEMA, "Profile schema version.", "identity",
      "coordinator.profile", "restart", "local", locked=True),
    F("id", "str", "", "Project id (lower-case letters, digits, . _ -).", "identity",
      "coordinator.profile", "restart", "local", locked=True),
    F("name", "str", "", "Display name.", "identity", "coordinator.profile"),
    F("version", "str", "1", "Profile version label.", "identity", "coordinator.profile"),
    F("adapter.module", "str", "", "Project adapter (module:Class).", "identity",
      "coordinator.adapters", "restart", "local"),
    F("tasks.source", "enum", "", "Task source when there is no adapter.", "identity",
      "coordinator.adapters", "restart", enum=["", "json", "toml"]),
    F("tasks.file", "str", "", "Task file (json/toml source).", "identity", "coordinator.adapters",
      "restart"),
    F("animaluprising.require_rule_amendment", "bool", True,
      "Refuse to start a sprint until AGENT_RULES.md carries the coordinator amendment.",
      "identity", "coordinator.au_adapter", alias_of="roblox.require_rule_amendment"),
    F("animaluprising.python", "list", [], "Python command for AU tools (default: the "
      "coordinator's own).", "identity", "coordinator.au_adapter", "restart", "local",
      item_type="str", alias_of="roblox.python"),
    F("animaluprising.lune", "str", "", "lune.exe path when not on PATH.", "identity",
      "coordinator.au_adapter", "restart", "local", alias_of="roblox.lune"),
    F("animaluprising.runtime_fingerprint", "str", "", "Runtime-vs-revision fingerprint "
      "mode (e.g. fnv1a32-blob); empty = off.", "identity", "coordinator.au_adapter", alias_of="roblox.runtime_fingerprint"),
    F("animaluprising.infra_checks", "list", ["rojo"], "Live checks before a session: rojo "
      "(Rojo's HTTP API), studio (the live Studio probe when configured). Left unset, it "
      "follows studio_sync: [rojo] with Rojo, nothing otherwise.", "identity",
      "coordinator.au_adapter", item_type="str", alias_of="roblox.infra_checks"),
    # v0.181.299 (Rojo optional): one switch every part of Foundry reads
    # (foundry_automation/studio_sync.py)
    F("animaluprising.studio_sync", "enum", "rojo", "How committed code gets into Studio: "
      "rojo (rojo serve + the Studio plugin sync the checkout), mcp_push (no Rojo: the gate "
      "pushes the scripts committed at HEAD through the Studio MCP before each run, only "
      "changed files), manual (no Rojo: the implementer copies the committed scripts into "
      "Studio by hand; the Studio script tools are allowed for the implementer only). In "
      "every mode the gate's pre-play check proves Studio holds HEAD. Linux Studio "
      "slots follow it too (Windows slots keep Rojo).", "identity", "coordinator.au_adapter",
      enum=["rojo", "mcp_push", "manual"], since="0.181.299", alias_of="roblox.studio_sync"),
    # v0.181.295: read by the AU adapter but missing here (TOML only)
    F("animaluprising.intermediate_outputs", "list", [], "Extra gate output files a sprint "
      "rewrites on every gate run (exact paths with {task}, no globs), beside the built-in "
      "ones; never a hygiene failure.", "identity", "coordinator.au_adapter", item_type="str", alias_of="roblox.intermediate_outputs"),
    F("animaluprising.live_test_sources", "list",
      ["tmp/guard/cmd/*.log", "tmp/guard/lune/*.log", "docs/progress/{task}_studio_lines.txt"],
      "Where the coordinator reads a sprint's live test output ({task} = sprint id).",
      "identity", "coordinator.au_adapter", item_type="str", alias_of="roblox.live_test_sources"),
    F("animaluprising.lune_reuse", "bool", True, "Carry a Lune pass over to a later revision "
      "whose Lune inputs are byte-identical (no re-run).", "identity",
      "coordinator.au_adapter", alias_of="roblox.lune_reuse"),
    F("animaluprising.lune_timeout_s", "int", 1800, "Seconds a Lune run may take (at least "
      "60).", "identity", "coordinator.au_adapter", min=60, alias_of="roblox.lune_timeout_s"),
    F("animaluprising.lune_workers", "int", 0, "Parallel Lune workers (AU_LUNE_WORKERS for "
      "run.luau). 0 = leave the environment alone.", "identity", "coordinator.au_adapter",
      min=0, alias_of="roblox.lune_workers"),
    F("animaluprising.review_evidence_item_chars", "int", 12000, "Most characters of one "
      "evidence item in a review packet.", "identity", "coordinator.au_adapter", min=1,
      alias_of="roblox.review_evidence_item_chars"),
    F("animaluprising.review_suite_lines", "int", 400, "Most suite verdict lines quoted in a "
      "review packet (the newest are kept).", "identity", "coordinator.au_adapter", min=1,
      alias_of="roblox.review_suite_lines"),
    F("animaluprising.stylua", "str", "", "stylua.exe path when not on PATH.", "identity",
      "coordinator.au_adapter", "restart", "local", alias_of="roblox.stylua"),
    # [roblox] (v0.181.304, Roblox game factory plan 3.4): every Roblox game's kit settings.
    # Empty = the game adapter's default (a new game: GAME_*; AnimalUprising: AU's values).
    F("roblox.studio_sync", "enum", "rojo", "How committed code gets into Studio: rojo (rojo "
      "serve + the Studio plugin sync the checkout), mcp_push (no Rojo: the gate pushes the "
      "scripts committed at HEAD through the Studio MCP before each run, only changed files), "
      "manual (no Rojo: the implementer copies the committed scripts into Studio by hand). In "
      "every mode the gate's pre-play check proves Studio holds HEAD. Linux Studio slots "
      "follow it too (Windows slots keep Rojo).", "identity", "coordinator.roblox_adapter", enum=["rojo", "mcp_push", "manual"],
      since="0.181.304"),
    F("roblox.infra_checks", "list", ["rojo"], "Live checks before a session: rojo (Rojo's HTTP "
      "API), studio (the live Studio probe when configured). Left unset, it follows "
      "studio_sync: [rojo] with Rojo, nothing otherwise.", "identity",
      "coordinator.roblox_adapter", item_type="str", since="0.181.304"),
    F("roblox.python", "list", [], "Python command for the game's tools (default: the "
      "coordinator's own).", "identity", "coordinator.roblox_adapter", "restart", "local",
      item_type="str"),
    F("roblox.lune", "str", "", "lune.exe path when not on PATH.", "identity",
      "coordinator.roblox_adapter", "restart", "local"),
    F("roblox.stylua", "str", "", "stylua.exe path when not on PATH.", "identity",
      "coordinator.roblox_adapter", "restart", "local"),
    # v0.181.335: the kit adapter reads these from [roblox] for every game; only AU's
    # [animaluprising] names had a control
    F("roblox.require_rule_amendment", "bool", True, "Refuse to start a sprint until the game's "
      "AGENT_RULES.md carries the coordinator amendment.", "identity",
      "coordinator.roblox_adapter", since="0.181.335"),
    F("roblox.review_evidence_item_chars", "int", 12000, "Most characters of one evidence item "
      "in a review packet.", "identity", "coordinator.roblox_adapter", min=1,
      since="0.181.335"),
    F("roblox.review_suite_lines", "int", 400, "Most suite verdict lines quoted in a review "
      "packet (the newest are kept).", "identity", "coordinator.roblox_adapter", min=1,
      since="0.181.335"),
    F("roblox.lune_reuse", "bool", True, "Carry a Lune pass over to a later revision whose Lune "
      "inputs are byte-identical (no re-run).", "identity", "coordinator.roblox_adapter",
      since="0.181.304"),
    F("roblox.lune_timeout_s", "int", 1800, "Seconds a Lune run may take (at least 60).",
      "identity", "coordinator.roblox_adapter", min=60, since="0.181.304"),
    F("roblox.lune_workers", "int", 0, "Parallel Lune workers (<PREFIX>_LUNE_WORKERS for "
      "run.luau). 0 = leave the environment alone.", "identity", "coordinator.roblox_adapter",
      min=0, since="0.181.304"),
    F("roblox.live_test_sources", "list",
      ["tmp/guard/cmd/*.log", "tmp/guard/lune/*.log", "docs/progress/{task}_studio_lines.txt"],
      "Where the coordinator reads a sprint's live test output ({task} = sprint id).",
      "identity", "coordinator.roblox_adapter", item_type="str", since="0.181.304"),
    F("roblox.intermediate_outputs", "list", [], "Extra gate output files a sprint rewrites on "
      "every gate run (exact paths with {task}, no globs), beside the built-in ones; never a "
      "hygiene failure.", "identity", "coordinator.roblox_adapter", item_type="str",
      since="0.181.304"),
    F("roblox.runtime_fingerprint", "str", "", "Runtime-vs-revision fingerprint mode (e.g. "
      "fnv1a32-blob); empty = off.", "identity", "coordinator.roblox_adapter",
      since="0.181.304"),
    F("roblox.env_prefix", "str", "", "The game's environment and device prefix: "
      "<PREFIX>_ALLOW_SCOPE for its commit hooks, <PREFIX>_LUNE_WORKERS, the device names "
      "<PREFIX>_1920x1080 ... Upper-case letters, digits and _. Empty = GAME (AnimalUprising: "
      "AU). Keep it equal to env_prefix in the game's game.toml.", "identity",
      "coordinator.roblox_adapter", since="0.181.304"),
    F("roblox.devices", "list", [], "The Studio Device Emulator devices the gate captures on, "
      "named <ANY>_<W>x<H> (e.g. GAME_1920x1080). Empty = the five default sizes (1920x1080, "
      "1366x768, 1024x768, 844x390, 390x844) named with env_prefix. Set, it is passed to the "
      "gate runner.", "identity",
      "coordinator.roblox_adapter", item_type="str", since="0.181.304"),
    F("roblox.run_last_suites", "list", [], "Regression suite ids the gate always runs last "
      "(a suite with no teardown). Empty = the runner's own (none; AnimalUprising: S46). Set, "
      "it is passed to the gate runner.", "identity",
      "coordinator.roblox_adapter", item_type="str", since="0.181.304"),
    F("roblox.evidence_folder", "str", "", "Where the gate writes a sprint's captures, repo "
      "relative, with {task}. Empty = docs/evidence/{task} (AnimalUprising: "
      "docs/evidence/UI-v3/{task}).", "identity", "coordinator.roblox_adapter",
      since="0.181.304"),
    F("roblox.lock_dir", "str", "", "The folder of the game's shared studio.lock. Empty = "
      "<PREFIX>_LOCK_DIR, else C:/Roblox/_scratch/<project id> on Windows, "
      "~/.foundry/_scratch/<project id> elsewhere (AnimalUprising: AU_LOCK_DIR or "
      "C:/Roblox/_scratch).", "identity", "coordinator.roblox_adapter", since="0.181.304"),
    F("roblox.secrets_dir_deny", "str", "", "A folder of secret files no session may read "
      "(a glob). Empty = C:/Roblox/_secrets/* on Windows, ~/.foundry/_secrets/* elsewhere.",
      "identity", "coordinator.roblox_adapter", since="0.181.304"),
    F("roblox.agent_prefix", "str", "", "Prefix of the game's own Kilo agents and skills "
      "(e.g. au- gives au-builder, au-helper). Empty = the adapter's own (a kit game: plain "
      "names, AnimalUprising: au-); \"-\" = plain names.",
      "identity", "coordinator.roblox_adapter", since="0.181.304"),
    F("roblox.rojo_port", "int", 34872, "Rojo's port (game.toml [ports] rojo; "
      "tools/rojo_serve.ps1 serves on it); Rojo runs only when studio_sync is rojo. Two games "
      "on one machine need two ports. The New Roblox game page picks a free pair and writes it "
      "here and in the game's game.toml; the doctor warns when the two differ.",
      "identity", "coordinator.roblox_adapter", min=1, max=65535, since="0.181.304"),
    F("roblox.push_bridge_port", "int", 34873, "The gate's local push bridge port (mcp_push "
      "fetches from 127.0.0.1:<port>). Two games on one machine need two ports. The New "
      "Roblox game page picks a free pair and writes it here and in the game's game.toml; the "
      "doctor warns when the two differ.", "identity",
      "coordinator.roblox_adapter", min=1, max=65535, since="0.181.304"),
    F("roblox.asset_pipeline", "bool", True, "The game's 3D assets, all three parts: Blender "
      "(local or pool, with the asset skill and the Blender notices in prompts), Media_Gen's 3D "
      "models (automation.media_gen_3d) and the asset judge (approval.asset_judge). Off = none "
      "of the three, whatever those two say. On = each of those two still has its own switch. "
      "2D pictures from Media_Gen are not part of it (automation.media_gen_images).", "identity",
      "coordinator.roblox_adapter", since="0.181.304"),
    F("roblox.studio_import", "bool", False, "The game lives in Studio first (D24): no sprint "
      "starts until its Studio import has landed. The owner runs `studio_gate import` with "
      "the place open in Studio and approves the import in the Inbox (it lands through Repo "
      "changes). New Roblox game sets it for a game that lives only in Studio.", "identity",
      "coordinator.roblox_adapter", since="0.181.328"),
    F("roblox.test_universe_id", "int", 0, "The TEST experience's universe id (0 = not set)."
      " The Studio gate refuses a place of another universe. game.toml [ids] has it too; this value wins.",
      "identity", "coordinator.roblox_adapter", min=0, since="0.181.304"),
    F("roblox.test_place_id", "int", 0, "The TEST place id (0 = not set)."
      " The only place the Studio gate pushes to and plays; any other place, a local file or 0 is refused (a Studio slot uses its own place, Access -> Machines). game.toml [ids] has it too; this value wins. AnimalUprising's gate does not use it.", "identity", "coordinator.roblox_adapter", min=0, since="0.181.304"),
    F("roblox.live_universe_id", "int", 0, "The LIVE experience's universe id (0 = not set)."
      " The Studio gate never pushes to, gates or plays a place of this universe. A LIVE id in game.toml [ids] counts too.", "identity", "coordinator.roblox_adapter", min=0,
      since="0.181.304"),
    F("roblox.never_publish_place_ids", "list", [], "Place ids nothing may ever publish to "
      "(the LIVE places)."
      " The Studio gate never pushes to, gates or plays these. A LIVE place in game.toml [ids] counts too.", "identity", "coordinator.roblox_adapter",
      item_type="int", since="0.181.304"),
    F("foundry.url", "str", "", "Foundry router URL.", "identity", "coordinator.foundry",
      "restart", "local"),
    F("foundry.key_env", "str", "", "Env var holding the orchestration key.", "identity",
      "coordinator.foundry", "restart", "local"),
    F("foundry.require_binding", "bool", True, "Refuse to run a session Foundry could not "
      "bind.", "identity", "coordinator.engine"),
    F("config_pull.enabled", "bool", True, "Pull the deployed router revision.", "identity",
      "coordinator.config_pull", "restart", "local"),
    F("config_pull.interval_seconds", "int", 60, "Seconds between pulls.", "identity",
      "coordinator.config_pull", "restart", "local", min=10),
    # v0.181.295: behaviour, so a project setting in a local-only table
    F("config_pull.kilo_config_apply", "bool", True, "When deployed role rules change, the "
      "coordinator rewrites the agent blocks of kilo.jsonc / opencode.jsonc to match. Off = "
      "the file is left as it is.", "identity", "coordinator.config_pull"),
    F("config_pull.kilo_config", "str", "", "The agent config file the coordinator edits "
      "(empty = kilo.jsonc, or opencode.jsonc for an OpenCode project, in the game checkout).",
      "identity", "coordinator.config_pull", "restart", "local"),
    # workspace ------------------------------------------------------------------
    F("workspace.path", "str", "", "Game repository checkout.", "workspace",
      "coordinator.profile", "restart", "local"),
    F("workspace.allowed_dirs", "list", [], "Workspace-relative dirs sessions may write at "
      "all (checked after each session). Role edit scopes live in role_rules.", "workspace",
      "coordinator.engine", item_type="str"),
    F("workspace.branch", "str", "main", "Work branch.", "workspace", "coordinator.git",
      "restart"),
    F("workspace.remote", "str", "origin", "Git remote.", "workspace", "coordinator.git",
      "restart"),
    # a new workstation's installer clones the game from these (LINUX_WORKSTATION_PLAN W3)
    # v0.181.305 (Roblox game factory plan 12.2): the Git hosting card. Game repos are plain
    # git: GitHub, a LAN Forgejo / Gitea, or any git server; nothing here calls a host's API.
    F("workspace.git_hosting", "enum", "github", "Where the game repo lives: github, lan (a git "
      "server on the LAN, e.g. Forgejo) or both (one primary plus a mirror the git server "
      "keeps; the coordinator only ever pushes to the primary).", "git_hosting",
      "coordinator.profile", enum=["github", "lan", "both"], since="0.181.305"),
    F("workspace.git_primary", "enum", "github", "In both mode: the primary remote (github or "
      "lan), the one the coordinator pushes to and the closeout waits for. clone_url and "
      "push_url are the primary's.", "git_hosting", "coordinator.profile",
      enum=["github", "lan"], since="0.181.305"),
    F("workspace.git_provider", "enum", "github", "The primary's software: github, forgejo "
      "(Forgejo or Gitea) or plain (any other git server). It changes help texts, web links and "
      "the push size when push_chunk_mb is -1 (forgejo: never in chunks); pushes are plain git "
      "on every host.", "git_hosting", "coordinator.profile",
      enum=["github", "forgejo", "plain"], since="0.181.305"),
    F("workspace.clone_url", "str", "", "Where a new workstation clones the game from (e.g. "
      "git@github.com:you/game.git, ssh://git@forgejo.lan:2222/you/game.git or an https URL). "
      "Used once, by the workstation installer.", "git_hosting", "coordinator.profile"),
    F("workspace.push_url", "str", "", "Where pushes go when that is not clone_url (the "
      "installer sets it as the remote's push URL after the clone). Empty = clone_url.",
      "git_hosting", "coordinator.profile", since="0.181.305"),
    F("workspace.repo_key_secret", "str", "", "A secret in this game's group on Access → "
      "Secrets that lets a new workstation clone the game: an ssh private key (deploy key) or an "
      "https token. Empty = the clone needs no key.", "git_hosting", "coordinator.profile"),
    F("workspace.ssh_host_key", "list", [], "The git server's ssh host keys, pinned (one line "
      "per key, as ssh-keyscan prints them: `host type key`; a bare `type key` line is for "
      "clone_url's host and push_url's host). Set = the installer trusts only these keys for "
      "the clone and later pushes; a different key stops them. Empty = trust on first use, as "
      "before.", "git_hosting", "coordinator.profile", item_type="str", since="0.181.305"),
    F("workspace.web_url", "str", "", "The repo's web page (e.g. https://github.com/you/game), "
      "for commit and branch links (the Control Center's commits and Studio import "
      "branches, and the Automation page's landed prep commits, v0.181.341; http(s) only).",
      "git_hosting", "coordinator.profile", since="0.181.305"),
    F("workspace.push_chunk_mb", "int", -1, "A closeout push bigger than this (MB on disk) "
      "goes in chunks. -1 = by git_provider: forgejo never, any other [automation] "
      "push_chunk_mb (1500, sized for GitHub's 2 GB per-push limit); 0 = never chunk (a LAN "
      "server with no limit).", "git_hosting",
      "coordinator.engine", min=-1, since="0.181.305"),
    F("workspace.mirror_url", "str", "", "In both mode: the mirror's repo URL. Foundry sets "
      "up the mirror on the git server (Access → Git servers, or the New Roblox game page: a "
      "push mirror to GitHub, or a pull mirror of GitHub) and fills this in a draft it made. "
      "The coordinator never pushes to it.",
      "git_hosting", "coordinator.profile", since="0.181.305"),
    F("workspace.mirror_key_secret", "str", "", "In both mode: the secret (in this game's "
      "group) the git server uses to reach the mirror (a push mirror's GitHub token). A "
      "record: the git server keeps its own copy.", "git_hosting", "coordinator.profile", since="0.181.305"),
    F("workspace.mirror_ssh_host_key", "list", [], "In both mode: the mirror server's pinned ssh "
      "host keys (one line per key): the LAN server's, when the mirror is on the LAN.", "git_hosting",
      "coordinator.profile", item_type="str", since="0.181.305"),
    F("workspace.mirror_web_url", "str", "", "In both mode: the mirror's web page. A "
      "record.", "git_hosting", "coordinator.profile",
      since="0.181.305"),
    F("workspace.single_workstation", "bool", True, "Only one workstation runs this project's "
      "sprints: the router keeps the active one (Access → Machines → Make active); another "
      "coordinator stays on standby. Fails open when the router can't answer.", "workspace",
      "coordinator.engine"),
    F("resources.exclusive", "list", [], "Resources one task holds at a time "
      "(e.g. studio:host, rojo:34872).", "workspace", "coordinator.engine", item_type="str"),
    F("resources.local_streams", "int", 1, "Local model sessions that run at once (sprints whose "
      "implementer is a local persona, e.g. Strata). Each holds one unit of `gpu`; more wait. "
      "Match the router: Backends -> Pool -> the local backend's helpers_allowed + 1 (a session "
      "over the router's limit is refused). Audio and image sprints no longer hold `gpu`: "
      "Media_Gen queues its own jobs.", "workspace", "coordinator.engine", "next_session",
      min=1, max=8),
    F("resources.claude_agents", "int", 0, "Sprint sessions served by Claude that run at once "
      "(sprints whose implementer persona is in resources.claude_personas); more wait. 0 = no "
      "cap.", "workspace", "coordinator.engine", "next_session", min=0, max=32),
    F("resources.claude_agents_over", "int", 2, "The Claude agent cap once Claude usage (the "
      "highest 5-hour / weekly window the router reports) reaches resources.claude_usage_pct. "
      "Running sessions finish; new ones wait.", "workspace", "coordinator.engine",
      "next_session", min=1, max=32),
    F("resources.claude_usage_pct", "float", 75.0, "Claude usage percent at which the Claude "
      "agent cap drops to resources.claude_agents_over.", "workspace", "coordinator.engine",
      "live", min=1, max=100),
    F("resources.claude_backend", "str", "meridian", "The router backend that serves Claude "
      "(its usage windows are read for resources.claude_usage_pct).", "workspace",
      "coordinator.engine", "live"),
    F("resources.claude_personas", "list", [], "Implementer personas whose sprint sessions "
      "count as Claude agents (empty = the implementer role's persona).", "workspace",
      "coordinator.engine", "next_session", item_type="str"),
    # client ---------------------------------------------------------------------
    F("client.kind", "enum", "kilo", "Coding client: kilo (Kilo Code, kilo serve) or opencode "
      "(OpenCode, opencode serve; 2.x or 1.x).", "client", "coordinator.adapters",
      "restart", enum=["kilo", "opencode", "fake", "scripted"]),
    F("client.api", "enum", "auto", "OpenCode only: its server API line. auto = ask the server "
      "(2.x answers /api/info); oc2 = OpenCode 2.x; oc1 = OpenCode 1.x (Kilo's API).", "client",
      "coordinator.adapters", "restart", enum=["auto", "oc1", "oc2"]),
    F("client.url", "str", "", "Agent server URL (Kilo default http://127.0.0.1:4096; OpenCode "
      "default: [automation] opencode_port, else the Foundry Client's OpenCode server port, "
      "4120 on a new install and 4097 on one set up before v0.181.303).", "client",
      "coordinator.kilo", "restart", "local"),
    F("client.password_env", "str", "", "Env var holding the agent server password "
      "(KILO_SERVER_PASSWORD / OPENCODE_SERVER_PASSWORD).", "client",
      "coordinator.kilo", "restart", "local"),
    F("client.provider", "str", "foundry", "Provider id in kilo.jsonc / opencode.jsonc.",
      "client", "coordinator.kilo", "restart"),
    F("client.agent", "str", "code", "Agent of the implementer session (Kilo: code; OpenCode: "
      "build).", "client", "coordinator.kilo", "next_session"),
    F("clients.*.kind", "enum", "opencode", "kilo or opencode.", "client",
      "coordinator.adapters", "restart", enum=["kilo", "opencode"]),
    F("clients.*.url", "str", "", "This server's URL.", "client", "coordinator.adapters",
      "restart", "local"),
    F("clients.*.password_env", "str", "", "Env var holding this server's password.", "client",
      "coordinator.adapters", "restart", "local"),
    F("clients.*.api", "enum", "auto", "OpenCode API line (auto, oc1, oc2).", "client",
      "coordinator.adapters", "restart", enum=["auto", "oc1", "oc2"]),
    F("clients.*.provider", "str", "foundry", "Provider id in this server's config.", "client",
      "coordinator.adapters", "restart"),
    F("clients.*.agent", "str", "", "The agent its sessions run as when the role asks for "
      "client.agent (OpenCode: build).", "client", "coordinator.adapters", "next_session"),
    F("clients.*.agents", "map", {}, "Agent name map for this server ({code = \"build\"}).",
      "client", "coordinator.adapters", "next_session", item_type="str"),
    F("clients.*.worker_client", "str", "", "The router client key its model calls arrive with "
      "(OpenCode: opencode).", "client", "coordinator.adapters", "next_session"),
    F("clients.*.config", "str", "", "Its config file (empty = <workspace>/opencode.jsonc or "
      "kilo.jsonc).", "client", "coordinator.adapters", "next_session", "local"),
    *[F(f"client_roles.{r}", "str", "", f"Which [clients] table the {r} sessions run on "
        f"(empty = [client]).", "client", "coordinator.adapters", "next_session")
      for r in ("implementer", "helper", "lead")],
    F("client.session_timeout_minutes", "int", 240, "Kilo session timeout.", "client",
      "coordinator.kilo", "next_session", min=1),
    F("client.compaction_grace_seconds", "int", 30, "Wait for Kilo's own continuation after "
      "compaction.", "client", "coordinator.engine", min=0),
    F("client.max_compaction_nudges", "int", 2, "Continue prompts after compaction.",
      "client", "coordinator.engine", min=0),
    F("client.prompt_admission_timeout_seconds", "int", 180, "A session the agent server "
      "reports idle with no answer to its prompt this many seconds after it was sent is "
      "treated as never started (instead of waiting for the session timeout).", "client",
      "coordinator.engine", min=1),
    F("client.permissions", "table", {}, "Legacy per-session Kilo permission rules "
      "(perm -> action or {pattern: action}). Prefer role_rules; kept for compatibility.",
      "client", "coordinator.adapters", "next_session"),
    F("prompts", "table", {}, "Prompt overrides.", "client", "coordinator.engine"),
    # roles ----------------------------------------------------------------------
    *[F(f"roles.{r}", "str", "", f"Foundry persona for the {r.replace('_', ' ')}.", "roles",
        "coordinator.engine", "next_session", role_binding=r) for r in PROFILE_ROLES],
    F("role_overrides.*.tasks", "list", [], "Explicit task ids this override applies to.",
      "roles", "coordinator.engine", "next_session", item_type="str"),
    *[F(f"role_overrides.*.{r}", "str", "", f"Persona for the {r.replace('_', ' ')} on these "
        f"tasks.", "roles", "coordinator.engine", "next_session", role_binding=r)
      for r in PROFILE_ROLES],
    # review & approval ----------------------------------------------------------
    F("review.required", "bool", True, "Every task needs an approving review.", "review",
      "coordinator.review"),
    F("review.deep_when", "list", [], "Task tags that use the deep reviewer.", "review",
      "coordinator.review", item_type="str"),
    F("review.max_diff_bytes", "int", 80000, "Largest diff sent to review.", "review",
      "coordinator.review", min=1000),
    F("review.max_tokens", "int", 4000, "Review answer budget.", "review",
      "coordinator.review", min=256),
    F("review.max_packet_chars", "int", 200000, "Review packet budget fallback.", "review",
      "coordinator.review", min=1000),
    F("review.incremental", "bool", True, "A re-review after changes-required looks at what "
      "changed since the reviewed commit, with the earlier findings; off = every review sees "
      "the whole sprint again.", "review", "coordinator.engine"),
    F("review.split_when_too_big", "bool", True, "A sprint whose source and test diff does not "
      "fit one review packet is reviewed in parts by file, approved only when every part is; "
      "off = the sprint is blocked as too big to review.", "review", "coordinator.engine"),
    F("review.max_evidence_items", "int", 24, "Most evidence items one review packet carries "
      "(the essential ones are always kept, then by priority).", "review",
      "coordinator.engine", min=1),
    F("review.question", "str", "", "An extra question every review is asked to answer "
      "(empty = none).", "review", "coordinator.engine"),
    F("approval.deps_accept_pending", "list", [], "Pending approval kinds a dependency may "
      "still have.", "review", "coordinator.engine", item_type="str"),
    F("approval.visual_model", "bool", False, "Model-judged visual approval (vision persona).",
      "review", "coordinator.visual_approval"),
    F("approval.visual_full_list_after_rounds", "int", 2, "After this many visual fix "
      "rounds of a sprint, every batch of frames is reviewed before anything goes back: one "
      "complete list of findings, and the fix session is told to re-capture and check every "
      "frame on it before it ends. 0 = from the first review on.", "review",
      "coordinator.visual_approval", min=0),
    # v0.181.295: read from the profile since 2026-11-04 but missing here (TOML only)
    F("approval.visual_rounds_max", "int", 0, "Review until clean: visual fix rounds a sprint "
      "may take before the rest of the findings are accepted with notes for the operator. "
      "Not set = off: the older one-round rule ([fast_lane] max_vision_rounds) holds. To turn "
      "it off again, use the reset button (a stored value is always at least 1).", "review",
      "coordinator.visual_approval", min=1),
    F("approval.visual_rounds_before_judge", "int", 2, "Review until clean: from this visual "
      "round on, a second vision model (roles.visual_judge) rules on each finding before it "
      "goes back to the sprint. Only with visual_rounds_max set; never above it.", "review",
      "coordinator.visual_approval", min=1),
    F("approval.visual_inconclusive_retries", "int", 6, "Review until clean: times an "
      "inconclusive visual review is tried again later before the sprint is accepted with "
      "notes. 0 = accept with notes after the one structured retry. Only with "
      "visual_rounds_max set.", "review", "coordinator.visual_approval", min=0),
    F("approval.visual_inconclusive_wait_s", "int", 1800, "Review until clean: seconds between "
      "those retries (at least 60). Only with visual_rounds_max set.", "review",
      "coordinator.visual_approval", min=60),
    F("approval.visual_batch_frames", "int", 10, "Most frames one visual review call looks at; "
      "more frames are sent in further calls.", "review", "coordinator.visual_approval",
      min=1),
    F("approval.visual_batch_mb", "float", 18.0, "Most image megabytes one visual review call "
      "sends (always at least one frame).", "review", "coordinator.visual_approval", min=0.1),
    F("approval.asset_judge", "bool", False, "Asset judge for 3D model sprints: a fresh "
      "vision session writes its own checklist from the reference images, then scores the "
      "model's renders shown under shuffled letters. Uses the approval rules with rubric "
      "\"asset\"; off = those rules are ignored.", "review", "coordinator.asset_judge"),
    F("approval.rules", "table", [], "Approval rules [{match, kind, stage, artifacts}]; an "
      "asset rule adds rubric = \"asset\", references / notes (globs with {asset}), scope_any "
      "(the plan must list one), asset_from (regexes, group 1 = asset id), max_frames and "
      "candidates (artifact globs with {task}, one per candidate: each candidate is scored on "
      "its own, blind, against the same checklist; the best one decides).",
      "review", "coordinator.engine"),
    F("verify.checks", "table", [], "Verification checks [{name, command, phase, ...}].",
      "review", "coordinator.engine"),
    F("artifacts", "table", {}, "Artifact locations.", "review", "coordinator.artifacts"),
    # lead -----------------------------------------------------------------------
    *[F(f"lead_manager.{k}",
        {bool: "bool", int: "int", str: "str", list: "list"}[type(v)], v,
        _LM_DESC.get(k, ""), "lead", "coordinator.lead",
        "restart" if k in ("supervisor", "repair_root", "router_repo") else "live",
        "local" if k in ("repair_root", "router_repo") else "project",
        item_type="str" if isinstance(v, list) else None,
        role_binding="lead" if k == "persona" else None,
        min=(1 if k in ("max_diagnoses", "max_quota_calls", "max_case_minutes",
                        "lead_timeout_minutes", "max_cases_per_task", "max_lead_calls_per_task",
                        "max_upgrade_minutes", "max_resuming_minutes",
                        "repair_broader_timeout_minutes")
             else 0 if isinstance(v, int) and not isinstance(v, bool) else None),
        enum=list(LEAD_SUPERVISOR_MODES) if k == "supervisor" else
        list(LEAD_BROADER_SELECT_MODES) if k == "repair_broader_select" else None)
      for k, v in LEAD_MANAGER_DEFAULTS.items()],
    # fast lane ------------------------------------------------------------------
    *[F(f"fast_lane.{k}", {bool: "bool", int: "int", str: "str", list: "list"}[type(v)], v,
        _FL_DESC.get(k, ""), "fast_lane", "coordinator.fast_lane",
        item_type="str" if isinstance(v, list) else None,
        min=(1 if k in ("gate_timeout_minutes", "max_red_gates_before_handoff",
                        "vision_parallel", "vision_batch_frames")
             else 0 if isinstance(v, int) and not isinstance(v, bool) else None))
      for k, v in FAST_LANE_DEFAULTS.items()],
    # scripted Studio gate ---------------------------------------------------------
    *[F(f"studio_calls.{k}", {bool: "bool", int: "int", str: "str", list: "list"}[type(v)], v,
        _SC_DESC.get(k, ""), "fast_lane", "coordinator.studio_calls",
        item_type="str" if isinstance(v, list) else None,
        min=(1 if k in ("call_timeout_seconds", "group_budget_minutes", "run_budget_minutes",
                        "full_run_budget_minutes", "host_timeout_minutes", "failure_lines")
             else 0 if isinstance(v, int) and not isinstance(v, bool) else None))
      for k, v in STUDIO_CALLS_DEFAULTS.items()],
    # Studio slots (named tables) --------------------------------------------------
    *[F(f"slots.*.{k}", t, v, d, "fast_lane", "coordinator.slots", item_type=it, min=mn,
        enum=SLOT_ENUMS.get(k))
      for k, t, v, d, it, mn in SLOT_FIELDS],
    # Blender on a slot (docs/plans/SLOT_BLENDER_PLAN.md B2) -----------------------------
    F("blender.slot", "str", "", "Blender runs on: empty = this PC; a slot id (e.g. slot-1) = "
      "that Studio slot's Blender, through foundry-blender (the sprint's files go there, the "
      "outputs come back; the local blender.exe is denied). A track bound to a slot uses its "
      "own slot.", "fast_lane", "coordinator.slot_blender"),
    # Blender pool (docs/plans/BLENDER_POOL_PLAN.md P1) ------------------------------------
    F("blender.pool", "list", [], "Blender pool: the workers every sprint's Blender run goes to, "
      "in order, as worker:jobs, e.g. slot-1:2, slot-2:2, local:1 (local = this PC, always the "
      "last choice). A run takes the worker its worktree used last when free, else the first "
      "free one, else waits (blender.pool_wait_seconds). Up to the total jobs of Blender sprints "
      "run at once. The local blender.exe is denied in sprints (the drop-in runs it). Empty = "
      "blender.slot or this PC, as before.", "fast_lane", "coordinator.slot_blender",
      "next_session", item_type="str"),
    F("blender.pool_wait_seconds", "int", 600, "Blender pool: how long a run waits when every "
      "worker is busy, then exits 75 (busy).", "fast_lane", "coordinator.slot_blender",
      "next_session", min=10, max=7200),
    F("blender.max_job_seconds", "int", 3600, "Blender on a slot: a job running longer than this "
      "is stopped, which frees its pool lock (0 = no limit). 2026-11-07: two hung jobs held "
      "slot-1's locks for 7 h 42 min.", "fast_lane", "coordinator.slot_blender", "next_session",
      min=0, max=86400),
    F("blender.local_exe", "str", "C:/Program Files/Blender Foundation/Blender 4.5/blender.exe",
      "Blender pool: this PC's Blender, used when `local` is a pool worker (keep it the same "
      "build as the slots').", "fast_lane", "coordinator.slot_blender", "next_session"),
    # build replay (docs/plans/BLENDER_BUILD_REPLAY_PLAN.md R1/R2) ----------------------
    F("blender.journal", "bool", False, "Build replay: keep a journal of every Blender run (the "
      "builder script with its diff from the last run, the arguments, timings, exit code, files "
      "back, the result lines and small render thumbnails), shown on the task page as Build "
      "replay. Runs through foundry-blender and (blender.journal_local) Blender on this PC are "
      "recorded; the big outputs are never copied.",
      "fast_lane", "coordinator.slot_blender", "next_session"),
    F("blender.journal_renders", "int", 12, "Build replay: render thumbnails kept per run (render "
      "views first). 0 = none.", "fast_lane", "coordinator.slot_blender", "next_session",
      min=0, max=24),
    F("blender.journal_thumb_px", "int", 256, "Build replay: thumbnail size in pixels (longest "
      "side).", "fast_lane", "coordinator.slot_blender", "next_session", min=64, max=512),
    F("blender.journal_keep_days", "int", 30, "Build replay: days a FINISHED task's journal is "
      "kept. A task that is not finished is never pruned.", "fast_lane",
      "coordinator.slot_blender", min=1),
    F("blender.journal_max_runs", "int", 200, "Build replay: runs kept per finished task (the "
      "newest).", "fast_lane", "coordinator.slot_blender", min=1),
    F("blender.journal_local", "bool", True, "Build replay: also journal Blender runs on THIS PC, "
      "read from the sprint's transcript (blender.exe calls). A render overwritten within the "
      "watch interval of its run can be missed. Needs blender.journal on.", "fast_lane",
      "coordinator.slot_blender"),
    F("blender.journal_watch_seconds", "int", 20, "Build replay: how often a busy sprint's "
      "transcript is read for new Blender runs on this PC (one Kilo request each).", "fast_lane",
      "coordinator.slot_blender", min=5, max=600),
    F("blender.journal_rerun", "bool", False, "Build replay: a run's \"Re-run on a slot\" button "
      "runs the same commit, builder script (the journal's copy) and arguments again on a Blender "
      "slot; the outputs stay in the journal (a new run, never the sprint's worktree). One "
      "re-run at a time.", "fast_lane", "coordinator.slot_blender"),
    F("blender.journal_tools", "list", ["selftest_all.py"], "Build replay: the game's tools that "
      "start Blender themselves; a sprint command running one of them is journaled as a Blender "
      "run on this PC.", "fast_lane", "coordinator.slot_blender", item_type="str"),
    # one fresh builder per model (docs/plans/BUILDER_PER_MODEL_PLAN.md, gap 9) ------------
    F("builder.enabled", "bool", False, "Builder per model (trial): Foundry writes the Kilo "
      "builder subagent into kilo.jsonc, and the sprints matching builder.tasks build each "
      "3D model in its own fresh builder session (it stops at mesh_report, side_check, "
      "ref_iou and renders; the sprint exports, uploads and commits). Off until the pilot "
      "shows a gain.", "fast_lane", "coordinator.builder", "next_session"),
    F("builder.tasks", "list", ["AS-*"], "Builder per model: the task ids (globs, e.g. AS-J03R) "
      "whose sprints use it. For the two-asset trial, name the two tasks.", "fast_lane",
      "coordinator.builder", "next_session", item_type="str"),
    F("builder.agent", "str", "", "Builder per model: the subagent's name in "
      "kilo.jsonc. Empty = <agent_prefix>builder (AnimalUprising: au-builder, a kit game: "
      "builder).", "fast_lane", "coordinator.builder", "next_session"),
    F("builder.game", "str", "", "Builder per model: the game named in the builder's prompt. "
      "Empty = the project name (AnimalUprising: Animal Uprising).", "fast_lane",
      "coordinator.builder", "next_session", since="0.181.304"),
    F("builder.skill", "str", "", "Builder per model: the asset skill the builder loads and "
      "may use. Empty = the project's asset skill (AnimalUprising: au-blender-asset, a kit "
      "game: roblox-blender-asset).", "fast_lane", "coordinator.builder", "next_session",
      since="0.181.304"),
    F("builder.secrets_deny", "str", "", "Builder per model: the secrets folder pattern the "
      "builder may never read or edit. Empty = [roblox] secrets_dir_deny, else "
      "C:/Roblox/_secrets/* on Windows (~/.foundry/_secrets/* elsewhere).", "fast_lane",
      "coordinator.builder", "next_session", since="0.181.304"),
    F("builder.model", "str", "", "Builder per model: the model the builder runs on, e.g. "
      "foundry/Foundry-Kilo-Sonnet. Empty = the calling sprint session's model.", "fast_lane",
      "coordinator.builder", "next_session"),
    F("builder.steps", "int", 200, "Builder per model: the most tool steps one builder session "
      "takes.", "fast_lane", "coordinator.builder", "next_session", min=10, max=1000),
    # Foundry-shipped Kilo skills (docs/plans/FOUNDRY_SKILLS_DELIVERY_PLAN.md, gap 7) -------
    F("skills.install", "list", [], "Kilo skills Foundry installs into the game's local skill "
      "folder (skills.target) and allows in kilo.jsonc, e.g. au-blender-asset, foundry-images. "
      "Kept up to date with Foundry's copy; a hand copy is backed up first; a skill taken off "
      "the list is removed if Foundry installed it. Empty = off.", "fast_lane",
      "coordinator.skills_install", "next_session", item_type="str"),
    F("skills.target", "str", ".kilo/skills", "Where the agent reads the game's skills (Kilo: "
      ".kilo/skills; an OpenCode project defaults to .opencode/skills), relative to "
      "the game checkout. Must be untracked in git (Foundry refuses to write into tracked "
      "files).", "fast_lane", "coordinator.skills_install", "next_session"),
    F("skills.check_seconds", "int", 300, "How often the installed skills are compared with "
      "Foundry's copy (a change to skills.install applies at once).", "fast_lane",
      "coordinator.skills_install", min=30, max=86400),
    F("skills.preload", "bool", True, "Put skill pages into every implement and repair prompt "
      "(skills.preload_always, then the skills the sprint plan names in its Skills section), "
      "so a session never has to choose to load them. Off = sessions get only the plan's list.",
      "fast_lane", "coordinator.skills_preload", "next_session"),
    F("skills.preload_always", "list", [], "Skills every implement and repair session gets, "
      "before the plan's own, e.g. au-luau-development, au-roblox-development.", "fast_lane",
      "coordinator.skills_preload", "next_session", item_type="str"),
    F("skills.preload_max_kb", "int", 24, "Most skill-page text one prompt carries; a skill "
      "past it is named for the session to load with the skill tool. 0 = name them all.",
      "fast_lane", "coordinator.skills_preload", "next_session", min=0, max=128),
    F("skills.preload_by_task", "map", {}, "Skills put into the prompts of matching sprints: "
      "sprint id glob -> list of skills, e.g. {\"AS-*\": [\"au-blender-asset\"]}. Every "
      "matching pattern adds its skills, after skills.preload_always.", "fast_lane",
      "coordinator.skills_preload", "next_session", item_type="list"),
    # the main checkout's Studio on a slot (docs/plans/LINUX_WORKSTATION_PLAN.md W2) ---------
    F("studio.main_slot", "str", "", "The MAIN sprints' Studio: empty = this PC's Studio (today); "
      "a slot id = that Studio slot, like a slot-bound track: the scripted gate runs there (its "
      "own lock, not studio.lock), Kilo's Studio MCP servers reach it, Studio repairs and reopens "
      "go there. The slot's Rojo serves committed code. The fast lane (which drives this PC's "
      "Studio) is off while it is set. Needs [studio_calls] to cover the tasks. For a main PC "
      "without Studio (Linux).", "fast_lane", "coordinator.slots"),
    F("blender.library", "str", "C:/Roblox/AssetLibrary", "The asset library's folder on the "
      "main PC (the game's Blender tools read model kits from it). When Blender runs on a slot, "
      "foundry-blender keeps a copy in the slot (only changed files are sent) and points "
      "AU_ASSET_LIBRARY and the hard-coded C:/Roblox/AssetLibrary paths at it. Empty = no "
      "library.", "fast_lane", "coordinator.slot_blender"),
    # helpers & lanes ------------------------------------------------------------
    F("helpers.enabled", "bool", False, "Read-only coding helpers on frontier quota.", "helpers",
      "coordinator.helpers"),
    F("helpers.order", "list", [], "Backend order for helpers.", "helpers",
      "coordinator.helpers", item_type="str"),
    F("helpers.selective", "list", [], "Backends used only for high-value units.", "helpers",
      "coordinator.helpers", item_type="str"),
    F("helpers.agent", "str", "", "Kilo agent of helper sessions. Empty = "
      "<agent_prefix>helper (AnimalUprising: au-helper, a kit game: helper).", "helpers",
      "coordinator.helpers", "next_session"),
    F("helpers.worker_client", "str", "", "Foundry client that runs helper sessions.",
      "helpers", "coordinator.helpers"),
    F("helpers.max_running", "int", 3, "Helpers running at once.", "helpers",
      "coordinator.helpers", min=0),
    F("helpers.backend_max_running", "map", {}, "Per-backend running cap.", "helpers",
      "coordinator.helpers", item_type="int"),
    F("helpers.max_units_per_task", "int", 8, "Helper units per task.", "helpers",
      "coordinator.helpers", min=0),
    F("helpers.poll_seconds", "int", 60, "Helper poll interval.", "helpers",
      "coordinator.helpers", min=1),
    F("helpers.timeout_minutes", "int", 30, "Helper execution timeout.", "helpers",
      "coordinator.helpers", min=1),
    F("helpers.startup_grace_seconds", "int", 180, "Fail an idle helper with no response "
      "after this.", "helpers", "coordinator.helpers", min=0),
    F("helpers.handoff_wait_minutes", "int", 15, "Wait for helpers at handoff.", "helpers",
      "coordinator.helpers", min=0),
    F("helpers.max_unit_requests", "int", 2, "Requests per unit.", "helpers",
      "coordinator.helpers", min=0),
    F("helpers.max_requests_per_report", "int", 4, "Requests per primary report.", "helpers",
      "coordinator.helpers", min=0),
    F("helpers.deny_tools", "list", [], "Tools helper sessions may never use.", "helpers",
      "coordinator.helpers", "next_session", item_type="str"),
    F("helpers.personas.*", "str", "", "Helper persona per backend.", "helpers",
      "coordinator.helpers", "next_session", role_binding="helper"),
    F("helpers.max_result_chars", "int", 20000, "Most characters of a helper's result kept "
      "and passed on.", "helpers", "coordinator.helpers", min=1),
    F("helpers.child_purposes", "map", {},
      "Subagent (Kilo task tool) name -> what its session counts as (planning, review, ...). "
      "An agent not listed counts as optional exploration. Setting it replaces the whole map. "
      "Empty = the project's <agent_prefix>planner (planning), <agent_prefix>review, "
      "deep-review and visual-review (review); AnimalUprising: au-planner, au-review ...",
      "helpers", "coordinator.helpers", item_type="str"),
    F("lanes.enabled", "bool", False, "Proactive helper lanes.", "helpers", "coordinator.lanes"),
    F("lanes.transcript_poll_seconds", "int", 20, "Transcript poll interval.", "helpers",
      "coordinator.lanes", min=1),
    F("lanes.max_lane_units_per_task", "int", 24, "Lane units per task.", "helpers",
      "coordinator.lanes", min=0),
    F("lanes.max_dispatches_per_task", "int", 16, "Lane dispatches per task.", "helpers",
      "coordinator.lanes", min=0),
    F("lanes.high_value_lanes", "list", [], "Lanes allowed on selective backends.", "helpers",
      "coordinator.lanes", item_type="str"),
    F("lanes.max_cards_per_delivery", "int", 6, "Cards per delivery.", "helpers",
      "coordinator.lanes", min=0),
    F("lanes.max_deliveries_per_session", "int", 3, "Deliveries per session.", "helpers",
      "coordinator.lanes", min=0),
    F("lanes.min_delivery_severity", "enum", "medium", "Lowest severity delivered.",
      "helpers", "coordinator.lanes", enum=["low", "medium", "high"]),
    F("lanes.skill_dirs", "list", [".kilo/skills"], "Skill folders lanes may read.", "helpers",
      "coordinator.lanes", item_type="str"),
    F("lanes.snapshot_max_bytes", "int", 400000, "Snapshot size cap.", "helpers",
      "coordinator.lanes", min=0),
    # v0.181.295: read by lanes.py / proactive.py but matched only by the lanes.* wildcard
    F("lanes.max_lane_units_lifetime", "int", 96, "Lane units per task over all its runs "
      "(runaway guard; when not set, 4 x max_lane_units_per_task).", "helpers",
      "coordinator.lanes", min=0),
    F("lanes.aging_seconds", "float", 900, "Queue aging: a waiting lane unit moves up one "
      "priority step for each this many seconds it has waited.", "helpers",
      "coordinator.lanes", min=1),
    F("lanes.max_retries", "int", 1, "Times a failed lane unit is retried.", "helpers",
      "coordinator.lanes", min=0),
    F("lanes.failure_commands", "list", ["lune", "gate.ps1", "done_check", "pytest",
                                         "rojo build", "selene", "luau-analyze", "stylua",
                                         "run_regression", "GateRunner"],
      "Command words whose failing output starts the failure-triage lane.", "helpers",
      "coordinator.lanes", item_type="str"),
    F("lanes.*.enabled", "bool", False, "Turns one lane on (with lanes.enabled on). A lane "
      "not switched on here does not run.", "helpers", "coordinator.lanes"),
    F("lanes.visual.persona", "str", "", "Visual lane persona.", "helpers", "coordinator.lanes",
      "next_session", role_binding="visual_reviewer"),
    F("lanes.*", "table", {}, "Other per-lane settings (kept verbatim).", "helpers",
      "coordinator.lanes"),
    # recovery -------------------------------------------------------------------
    *[F(f"lifecycle.{k}", "bool" if isinstance(v, bool) else "int", v, _LC_DESC.get(k, ""),
        "recovery", "coordinator.evidence" if k == "runtime_bind_window_s"
        else "coordinator.engine", min=None if isinstance(v, bool) else 0)
      for k, v in LIFECYCLE_DEFAULTS.items()],
    F("frontier_primary.enabled", "bool", False, "Frontier primary handoff.", "recovery",
      "coordinator.frontier"),
    F("frontier_primary.persona", "str", "", "Frontier primary persona.", "recovery",
      "coordinator.frontier", "next_session", role_binding="implementer"),
    F("frontier_primary.max_turns", "int", 3, "Turns per frontier phase.", "recovery",
      "coordinator.frontier", min=1),
    F("frontier_primary.max_minutes", "int", 120, "Minutes per frontier phase.", "recovery",
      "coordinator.frontier", min=1),
    F("frontier_primary.max_phases_per_task", "int", 1, "Frontier phases per task.",
      "recovery", "coordinator.frontier", min=0),
    F("frontier_primary.cooldown_minutes", "int", 60, "Cooldown between phases.", "recovery",
      "coordinator.frontier", min=0),
    F("retry_guidance.enabled", "bool", False, "One bounded frontier consultation before "
      "repair attempts run out.", "recovery", "coordinator.retry_guidance"),
    F("retry_guidance.persona", "str", "", "Adviser persona (default roles.planner).",
      "recovery", "coordinator.retry_guidance", role_binding="planner"),
    F("retry_guidance.local_fallback", "bool", False, "Fall back to the local model when paid "
      "quota is refused.", "recovery", "coordinator.retry_guidance", since="0.130.20"),
    F("retry_guidance.extra_attempts", "int", 1, "Attempts the guidance may add.", "recovery",
      "coordinator.retry_guidance", min=0),
    F("retry_guidance.max_tokens", "int", 2000, "Answer budget.", "recovery",
      "coordinator.retry_guidance", min=128),
    F("retry_guidance.timeout_seconds", "int", 60, "Call timeout.", "recovery",
      "coordinator.retry_guidance", min=5),
    # limits ---------------------------------------------------------------------
    F("limits.max_attempts", "int", 3, "Attempts per task.", "limits", C, min=1),
    F("limits.max_sessions_per_task", "int", 8, "Sessions per task.", "limits", C, min=1),
    F("limits.max_review_calls", "int", 4, "Review calls per task.", "limits", C, min=1),
    F("limits.max_closeout_attempts", "int", 2, "Closeout attempts.", "limits", C, min=1),
    F("limits.session_timeout_minutes", "int", 240, "Session timeout.", "limits", C, min=1),
    F("limits.max_task_minutes", "int", 1440, "Active time per task (implementing, "
      "verifying, reviewing, closing; idle and parked time not counted).", "limits", C, min=1),
    F("limits.infra_retry_abort_seconds", "int", 300, "Continuous Kilo retry (router or "
      "model outage) before the session is stopped as a free infra wait (0 = never).",
      "limits", C, min=0),
    F("limits.auto_resume_after_budget_reset", "bool", True, "Resume after a budget window "
      "resets.", "limits", C),
    F("limits.live_checkpoint_seconds", "int", 120, "Kilo checkpoint refresh (0 = off).",
      "limits", C, min=0),
    F("limits.question_withdrawn_grace_seconds", "int", 60, "Resume after a withdrawn "
      "question (0 = never).", "limits", C, min=0),
    F("limits.context_guard_seconds", "int", 30, "How often a running session's context use "
      "is measured, so it commits and hands off before the model's window overflows "
      "(0 = never measured).", "limits", C, min=0),
    F("limits.context_wrapup_margin_tokens", "int", 24000, "Tokens kept free below the model's "
      "usable window when a session is told to wrap up (room for one large tool result).",
      "limits", C, min=0),
    F("limits.local_fallback_probe_seconds", "int", 600, "How often a sprint that fell back to "
      "the local model checks whether its paid route answers again (0 = never).", "limits",
      C, min=0),
    F("auto_queue_followups.*", "list", [], "Task -> follow-up tasks queued when it is "
      "approved.", "limits", C, item_type="str"),
    # [automation] (revamp B5-B13) ----------------------------------------------
    *[F(f"automation.{k}",
        "enum" if k in _AUTO_ENUMS else
        {bool: "bool", int: "int", str: "str", list: "list"}[type(v)],
        v, _AUTO_DESC.get(k, ""), "decisions", "coordinator.automation",
        "next_session" if k in ("subagents_allowed", "memory_delta") else
        "restart" if k in ("opencode_port",) else "live",
        enum=list(_AUTO_ENUMS[k]) if k in _AUTO_ENUMS else None,
        item_type=("table" if k == "scope_auto_approve" else "str")
        if isinstance(v, list) else None,
        min=0 if isinstance(v, int) and not isinstance(v, bool) else None,
        max={"opencode_port": 65535, "blind_review_percent": 100, "broken_lines": 10,
             "fixed_tasks_count": 100, "fixed_tasks_times": 10, "fixed_tasks_minutes": 180, "fixed_tasks_attempts": 5,
             "picture_labels": 300}.get(k),
        since="revamp",
        role_binding="deep_reviewer" if k in ("second_look_persona", "blind_review_persona",
                                              "split_sprints_persona") else
        "visual_reviewer" if k in ("player_walk_persona", "player_walk_reader") else
        "reviewer" if k == "checks_first_persona" else None)
      for k, v in AUTOMATION_DEFAULTS.items()],
    # git ------------------------------------------------------------------------
    F("commit.prefix", "str", "{task}:", "Commit message prefix.", "git", "coordinator.git"),
    F("commit.require_prefix", "bool", True, "Refuse commits without the prefix.", "git",
      "coordinator.git"),
    F("publish.mode", "enum", "none", "Publish mode.", "git", "coordinator.git",
      enum=["none", "push", "verify_only"]),
    F("publish.remote", "str", "origin", "Publish remote.", "git", "coordinator.git"),
    F("publish.branch", "str", "", "Publish branch.", "git", "coordinator.git"),
    F("closeout.mode", "str", "session", "Closeout mode.", "git", "coordinator.engine"),
    F("closeout.exempt_paths", "list", [], "Files a CLOSE session writes; changing them after "
      "review doesn't void it.", "git", "coordinator.engine", item_type="str"),
    F("closeout.template", "bool", True, "The coordinator writes and commits the closeout "
      "documents itself from the project's template (when the adapter has one); a CLOSE "
      "session runs only when that fails. Off = always a CLOSE session.", "git",
      "coordinator.engine"),
    F("closeout.steps_text", "str", "", "The closeout steps a CLOSE session is given (and a "
      "build review must not ask for). Empty = \"Run the closeout steps.\"", "git",
      "coordinator.adapters", "next_session"),
    # telemetry / training -------------------------------------------------------
    F("telemetry.context_checkpoints", "list", [], "Context checkpoint markers.", "telemetry",
      "coordinator.telemetry", "restart", item_type="int"),
    F("telemetry.key_env", "str", "", "Env var with a telemetry key.", "telemetry",
      "coordinator.telemetry", "restart", "local"),
    # 2026-10-28 (Victor: "everything should be configurable in UI"): every pipeline
    # setting is its own control; only the per-dataset policy rules stay a raw table
    *[F(f"training.{k}", t, d, desc, "telemetry", "training.pipeline", **kw)
      for k, t, d, desc, kw in (
        ("enabled", "bool", False, "Build training data for this project (the coordinator writes "
         "a manifest per attempt; the pipeline ingests, curates and exports).", {}),
        ("sources", "list", ["kilo", "opencode", "foundry", "coordinator", "git"], "What the pipeline "
         "reads: kilo, opencode, foundry, coordinator, git, cline.", {"item_type": "str"}),
        ("artifact_roots", "list", [], "Folders screenshots may be read from.",
         {"item_type": "str"}),
        ("allowed_email_domains", "list", [], "E-mail domains kept unredacted.",
         {"item_type": "str"}),
        ("local_models", "list", [], "Model names that count as the local model (authorship).",
         {"item_type": "str"}),
        ("local_personas", "list", [], "Personas that count as the local model.",
         {"item_type": "str"}),
        ("unbound_project", "str", "", "Pseudo-project for Foundry captures with no project "
         "(Cline, Chat, AnythingLLM, brain): they feed the call-level dataset. Empty = skipped.",
         {}),
        ("split.eval_fraction", "float", 0.15, "Share of tasks held out for evaluation.",
         {"min": 0, "max": 0.9}),
        ("split.seed", "str", "v1", "Split seed (changing it reshuffles train/eval).", {}),
        ("split.heldout_projects", "list", [], "Projects that go to eval only.",
         {"item_type": "str"}),
        ("split.time_cutoff", "str", "", "ISO date: tasks first seen at/after it go to eval.",
         {}),
        ("retention.raw_days", "int", 30, "Days raw ingested data is kept.", {"min": 1}),
        ("retention.normalized_days", "int", 180, "Days normalized episodes are kept.",
         {"min": 1}),
        ("export.targets", "list", ["canonical", "chatml-tools"], "Export formats: canonical, "
         "chatml-tools.", {"item_type": "str"}),
        ("export.allow_frontier_targets", "bool", True, "Let frontier-model text be a training "
         "target (the owner's keep-everything decision; the provider's terms apply). Only "
         "read when the selection policy is on (training.exclude).", {}),
        ("export.include_reasoning", "bool", False, "Keep each turn's reasoning "
         "(reasoning_content) in exports.", {}),
        ("export.worked_examples", "bool", True, "Keep the worked example a building session's first "
         "prompt may hold (work examples). Off: its text is left out. Each conversation says "
         "in both cases which sprint it shows.", {}),
        ("export.calls_quality", "enum", "verified", "Call-level dataset: verified = a positive "
         "coordinator label; accepted = also the calls of sessions whose work is in an approved "
         "sprint; ok = succeeded and not rated down.",
         {"enum": ["verified", "accepted", "ok"]}),
        ("export.calls_purposes", "list", ["agent_turn"], "Call-level dataset: which capture "
         "purposes (agent_turn, brain_route, frontier_assist, research, ...).",
         {"item_type": "str"}),
        ("auto.enabled", "bool", True, "Run the pipeline automatically after each sprint.", {}),
        ("auto.upload", "bool", True, "Upload validated datasets to this Foundry.", {}),
        ("auto.kinds", "list", ["sft", "correction", "multimodal"], "Datasets the automatic run "
         "builds: sft, correction, multimodal, calls, preference.", {"item_type": "str"}),
        ("auto.targets", "list", [], "Formats the automatic run exports (empty = the export "
         "targets).", {"item_type": "str"}),
        ("auto.foundry_url", "str", "", "Upload URL (empty = the profile's Foundry URL).", {}),
        ("auto.kilo_url", "str", "", "Kilo URL for ingest (empty = the profile's client URL).",
         {}),
        ("auto.library", "str", "", "Workstation dataset library folder (empty = default).", {}),
        ("capture.on_failure", "enum", "warn", "When a training manifest can't be written: "
         "ignore, warn, or hold the task.", {"enum": ["ignore", "warn", "hold"]}),
        ("tags.widgets", "list", [], "Extra widget names to tag.", {"item_type": "str"}),
      )],
    F("training.auto.key_env", "str", "", "Env var with the upload key.", "telemetry",
      "training.pipeline", "live", "local"),
    F("training.spool", "str", "", "Folder for training manifests and the automatic run's log "
      "(empty = training-spool in the coordinator state folder).", "telemetry",
      "coordinator.training_hook", "live", "local"),
    F("training.auto.store", "str", "", "The automatic run's store folder (empty = the "
      "pipeline's default).", "telemetry", "coordinator.training_hook", "live", "local"),
    F("training.policy", "table", {}, "Per-dataset curation rules ({sft: {require: [...], "
      "max_tokens}, correction: {...}, ...}).", "telemetry", "training.pipeline"),
    # operator assistant / service checks (v0.181.295: read, but missing here) ----------
    F("assistant.persona", "str", "", "Persona the coordinator's assistant plans with (the "
      "Ask view: what you want done -> queued work). Empty = roles.planner, else the reviewer "
      "persona.", "decisions", "coordinator.assistant", role_binding="planner"),
    F("services.*.enabled", "bool", True, "Per service-catalog entry (by name, e.g. router, "
      "local-model): false = its check is skipped and it counts as unknown, never as down.",
      "workspace", "coordinator.services"),
    F("services.*.url", "str", "", "Where this machine reaches the service's health URL "
      "(empty = the catalog's).", "workspace", "coordinator.services", "live", "local"),
    F("services.*.host", "str", "", "Host of the service's port check (empty = 127.0.0.1).",
      "workspace", "coordinator.services", "live", "local"),
    F("services.*.port", "int", 0, "Port of the service's port check (0 = the catalog's).",
      "workspace", "coordinator.services", "live", "local", min=0),
    # router-wide ----------------------------------------------------------------
    F("backends.*.cutoff_pct", "float", 95.0, "Stop using this backend's subscription at this "
      "usage % (writes the backend's usage_limit_pct).", "router", "router.quota_gate",
      scope="router", min=1, max=100),
]
del F

# --------------------------------------------------------------------------- [prep_queue]
# Self-driving part 3 (2026-10-28, foundry_coordinator/prep_queue.py): queued repo changes
# (patch, branch or script) land on the main checkout at a safe point, all or nothing,
# through the project's hooks, then one push and the entries' after-actions. The queue's
# entries live in the coordinator store (Automation -> Repo changes); these are its knobs.
PREP_QUEUE_DEFAULTS = {
    "enabled": True,
    "check_every_seconds": 60,                # safe-point check interval while entries wait
    "pull": True,                             # fast-forward pull before landing
    "push": True,                             # one push per landed batch (publish policy)
    "commit_timeout_seconds": 600,            # one commit through the project's hooks
    "script_timeout_seconds": 600,            # a script entry / a run: after-action
    "hold_minutes": 1440,                     # default expiry of an entry's task holds
    "live_session_max_age_minutes": 360,      # an unended session older than this is ignored
    # 2026-10-29: CHANGES_REQUIRED has no live session (between sessions), same as a track
    # merge's quiet rule; with it here a landing never found a safe point between sprints
    "block_states": ["IMPLEMENTING", "VERIFYING", "REVIEWING", "APPROVED",
                     "CLOSING"],              # a main-checkout task here = mid-sprint
}
_PQ_DESC = {
    "enabled": "Land queued repo changes (Automation → Repo changes) at a safe point.",
    "check_every_seconds": "How often the coordinator looks for a safe point while entries wait.",
    "pull": "Fast-forward pull the main checkout before landing a batch.",
    "push": "Push once after a batch lands (the project's publish policy still applies).",
    "commit_timeout_seconds": "Time one commit may take through the project's hooks.",
    "script_timeout_seconds": "Time a script entry or a run: after-action may take.",
    "hold_minutes": "Default expiry of the task holds an entry places.",
    "live_session_max_age_minutes": "An unended session row older than this does not block "
                                    "landing (the self-heal sweep ends dead sessions).",
    "block_states": "Task states that mean a sprint is mid-way in the main checkout; nothing "
                    "lands while a main-checkout task is in one.",
}


def prep_queue_table(path: str, raw) -> dict:
    tbl = {k: v for k, v in raw.items() if k in PREP_QUEUE_DEFAULTS} \
        if isinstance(raw, dict) else raw
    out = _typed_table("prep_queue", tbl, PREP_QUEUE_DEFAULTS, path, nonempty_str=True)
    for k in ("check_every_seconds", "commit_timeout_seconds", "script_timeout_seconds",
              "hold_minutes", "live_session_max_age_minutes"):
        if out[k] < 1:
            raise SettingsError(f"{path}: prep_queue.{k} must be at least 1", f"prep_queue.{k}")
    out["block_states"] = [s.strip().upper() for s in out["block_states"]]
    return out


TABLES.append(Table("prep_queue", "Repo changes (prep queue)", "git",
                    "Queued patches, branches and scripts that land on the main checkout at a "
                    "safe point, all or nothing, through the project's hooks."))
TABLES_BY_NAME["prep_queue"] = TABLES[-1]
FIELDS.extend(
    Field(f"prep_queue.{k}", {bool: "bool", int: "int", list: "list"}[type(v)], v,
      _PQ_DESC.get(k, ""), "git", "coordinator.prep_queue",
      item_type="str" if isinstance(v, list) else None,
      min=1 if isinstance(v, int) and not isinstance(v, bool) else None)
    for k, v in PREP_QUEUE_DEFAULTS.items())

# --------------------------------------------------------------------------- not a game (v0.181.432)

# [software]: a project that is not a game (project_kind.py reads and checks it). The settings
# page draws this table only for a project that has it.
SOFTWARE_CHOICES = {"kind": ("python", "blank"), "env": ("none", "python"),
                    "git_hooks": ("run", "off"), "acceptance": ("off", "report", "require")}
SOFTWARE_BOUNDS = {"setup_timeout_seconds": (1, 86400), "output_max_kb": (16, 65536),
                   "sprints_at_once": (1, 8)}
SOFTWARE_DEFAULTS = {
    "kind": "python", "env": "none", "setup_command": [], "setup_files": [],
    "setup_timeout_seconds": 900, "check_env": [], "git_hooks": "run", "fresh_copy": True,
    "locked_files": [
        # Python
        "conftest.py", "pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml", "tox.ini",
        "setup.cfg", "setup.py", "sitecustomize.py", "usercustomize.py", "noxfile.py", "mypy.ini",
        ".mypy.ini", "ruff.toml", ".ruff.toml", ".flake8", ".coveragerc", "pyproject.toml",
        # JavaScript
        "package.json", ".npmrc", ".yarnrc", ".yarnrc.yml", ".pnpmfile.cjs", "pnpm-workspace.yaml",
        "bunfig.toml", "deno.json", "deno.jsonc", "tsconfig*.json", "jest.config.*", "jest.setup.*",
        "vitest.config.*", "vitest.workspace.*", "vite.config.*", "playwright.config.*",
        "cypress.config.*", "karma.conf.*", ".mocharc.*", "ava.config.*", "eslint.config.*", ".eslintrc*",
        "node_modules/",
        # everything else
        "Makefile", "GNUmakefile", "*.mk", "justfile", ".justfile", "Taskfile.y*ml", "Rakefile",
        ".rspec", "CMakeLists.txt", "Cargo.toml", ".cargo/", "build.gradle*", "settings.gradle*",
        "gradle.properties", "pom.xml", "composer.json", "phpunit.xml*"],
    "acceptance": "report", "acceptance_dir": "tests/acceptance", "output_max_kb": 1024,
    "try_text": "", "sprints_at_once": 1,
}
_SW_DESC = {
    "kind": "What kind of project this is: python, or blank (you name the commands). Set when the "
            "project is made; it stays.",
    "env": "python: every run of the checks gets a Python environment, in the coordinator's folder, "
           "and {python} in a check is that Python. none: {python} is the coordinator's.",
    "setup_command": "Runs before the checks, one word per line (e.g. {python}, -m, pip, install, "
                     "-r, requirements.txt). With env = python: once per new environment. Otherwise "
                     "before every run of the checks. Empty: nothing.",
    "setup_files": "The files the setup reads (e.g. requirements.txt). When one of them changes, a "
                   "new environment is made.",
    "setup_timeout_seconds": "The longest the setup may take.",
    "check_env": "More variables a check may see, by name. A check sees only the few every program "
                 "needs; names that look like a key are refused.",
    "git_hooks": "run: the coordinator's commits run the repository's git hooks, as for games. A "
                 "hook is code a sprint can write, and it runs with the coordinator's access. off: "
                 "the coordinator's own git commands run none.",
    "fresh_copy": "The checks run on a copy of exactly the commit, in the coordinator's folder: "
                  "files that are ignored or not committed cannot change a result. Off: they run "
                  "in the working folder.",
    "locked_files": "Files that decide what the checks do: a sprint that changes, removes or adds "
                    "one is sent back, unless its entry in the task file named it under "
                    "changes_checks when it was approved. A name without a folder means that file in "
                    "any folder; a folder ends with /. Of package.json, pyproject.toml, "
                    "composer.json and Cargo.toml only the parts that can change a check count. "
                    "A program or settings file that a check's command names is always one of them. "
                    "Package lists and lock files are not: the review is told what changed there.",
    "acceptance": "A sprint's own tests in the acceptance folder, under its id. report: the review "
                  "is told when there are none. require: a sprint without them is sent back. off: "
                  "not looked at.",
    "acceptance_dir": "The folder with a folder of acceptance tests per sprint. Tests that are "
                      "there when a sprint starts cannot be changed by it.",
    "output_max_kb": "How much of a check's output is kept; the middle of a longer one is left out.",
    "try_text": "How to try the result, in your own words.",
    "sprints_at_once": "How many sprints of this project may run at the same time, the one in the "
                       "main folder included. 1: one after the other. From 2 on you can start others "
                       "beside it on the Tracks page, each in a folder of its own under .tracks; "
                       "nothing starts by itself. It only lowers what this PC allows: max_agents "
                       "(all projects together) must be 2 or more, and the limits for Claude agents "
                       "and the local model hold as before. Back to 1: what runs is finished, one "
                       "after the other, and no new one can be started.",
}
TABLES.append(Table("software", "Project that is not a game", "identity",
                    "How the coordinator runs this project's own checks. The commands themselves "
                    "are under Verification checks.", strict=True))
TABLES_BY_NAME["software"] = TABLES[-1]
FIELDS.extend(
    Field(f"software.{k}", "enum" if k in SOFTWARE_CHOICES else
          {bool: "bool", int: "int", str: "str", list: "list"}[type(v)], v,
          _SW_DESC[k], "identity", "coordinator.software_adapter",
          enum=list(SOFTWARE_CHOICES[k]) if k in SOFTWARE_CHOICES else None,
          item_type="str" if isinstance(v, list) else None,
          min=SOFTWARE_BOUNDS.get(k, (None, None))[0], max=SOFTWARE_BOUNDS.get(k, (None, None))[1],
          locked=k == "kind", since="0.181.432")
    for k, v in SOFTWARE_DEFAULTS.items())

# --------------------------------------------------------------------------- admin-only (D17)

# Plan 6 / D17: a project's owner who is not an admin changes only these fields: the game's
# own test place and the sprint flow (limits, review, approval rounds, commit and closeout
# text, memory). Everything else is admin-only, also every key the schema does not describe:
# slots, agent assignments, personas, agents, models and backends, router endpoints and URLs,
# never-publish ids and publishing, commands and modules the coordinator runs, paths outside
# the repo, secrets, and the role rules. An allow-list, so a new field is admin-only until
# it is listed here.
OWNER_EDITABLE_KEYS = frozenset((
    "name", "version",
    "roblox.devices", "roblox.run_last_suites",
    "roblox.lune_timeout_s", "roblox.lune_workers",
    "review.required", "review.deep_when", "review.max_diff_bytes", "review.max_tokens",
    "review.max_packet_chars", "review.incremental", "review.split_when_too_big",
    "review.max_evidence_items", "review.question",
    "approval.deps_accept_pending", "approval.visual_full_list_after_rounds",
    "approval.visual_rounds_max", "approval.visual_rounds_before_judge",
    "approval.visual_inconclusive_retries", "approval.visual_inconclusive_wait_s",
    "approval.visual_batch_frames", "approval.visual_batch_mb",
    "limits.max_attempts", "limits.max_sessions_per_task", "limits.max_review_calls",
    "limits.max_closeout_attempts", "limits.session_timeout_minutes", "limits.max_task_minutes",
    "limits.infra_retry_abort_seconds", "limits.auto_resume_after_budget_reset",
    "limits.live_checkpoint_seconds", "limits.question_withdrawn_grace_seconds",
    "limits.context_guard_seconds", "limits.context_wrapup_margin_tokens",
    "limits.local_fallback_probe_seconds",
    "commit.prefix", "commit.require_prefix", "closeout.template", "closeout.steps_text",
    "automation.decision_timeout_minutes", "automation.track_fixes_first",
    "automation.main_one_sprint_at_a_time", "automation.reword_commits",
    "automation.no_progress_sessions", "automation.memory_delta", "automation.project_memory",
    "automation.memory_slice_tokens", "automation.memory_decisions",
    "automation.memory_note_max_chars", "automation.playbook", "automation.task_minutes_auto_extend",
    "automation.review_beside_checks", "automation.served_model_alert",
    "automation.merge_red_repair",
))


def is_admin_only(path: str) -> bool:
    """Whether a dotted settings path is one only an admin changes (D17): every path but the
    owner-editable fields, matched exactly (no wildcard, alias or undescribed key)."""
    return path not in OWNER_EDITABLE_KEYS


OWNER_STR_MAX = 4000            # an owner's text field (review question, closeout text)
OWNER_LIST_MAX = 50             # an owner's list (devices, last suites), items up to 200 chars


def owner_value_problem(path: str, value: Any) -> Optional[str]:
    """Why an owner may not store `value` at owner-editable `path` (None when it fits):
    the field's own check, then bounds no owner goes past (shared capacity: one owner's
    numbers must not hold the shared agents or the subscription). A number is at most ten
    times the field's default, and never less than 1440."""
    f = FIELDS_BY_KEY.get(path)
    if f is None:
        return "not a setting"
    err = check_value(f, value)
    if err:
        return err
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        d = f.default if isinstance(f.default, (int, float)) and not isinstance(f.default, bool) else 0
        cap = max(10 * abs(d), 1440)
        if f.max is not None:
            cap = min(cap, f.max)
        return f"at most {cap}" if value > cap else None
    if isinstance(value, str):
        return f"at most {OWNER_STR_MAX} characters" if len(value) > OWNER_STR_MAX else None
    if isinstance(value, list):
        if len(value) > OWNER_LIST_MAX:
            return f"at most {OWNER_LIST_MAX} items"
        if any(not isinstance(x, str) or len(x) > 200 for x in value):
            return "items are text of at most 200 characters"
    return None


for _f in FIELDS:
    _f.admin_only = is_admin_only(_f.key)
_owner_tables = {k.split(".", 1)[0] for k in OWNER_EDITABLE_KEYS}
for _t in TABLES:
    _t.admin_only = _t.table not in _owner_tables

FIELDS_BY_KEY = {f.key: f for f in FIELDS}
LOCAL_KEYS = tuple(f.key for f in FIELDS if f.scope == "local")


def find_field(path: str) -> Optional[Field]:
    """The field describing a dotted path (wildcards matched segment-wise;
    an exact key beats a wildcard)."""
    if path in FIELDS_BY_KEY:
        return FIELDS_BY_KEY[path]
    segs = path.split(".")
    best = None
    for f in FIELDS:
        fs = f.key.split(".")
        if len(fs) != len(segs) or "*" not in fs:
            continue
        if all(a == "*" or a == b for a, b in zip(fs, segs)):
            stars = fs.count("*")
            if best is None or stars < best[0]:
                best = (stars, f)
    return best[1] if best else None


def is_local_key(path: str) -> bool:
    f = find_field(path)
    if f is not None:
        return f.scope == "local"
    if path.rsplit(".", 1)[-1].endswith("_env"):
        return True
    # an undeclared key of a local-only table ([config_pull], [adapter]) is local too
    t = TABLES_BY_NAME.get(path.split(".", 1)[0])
    return bool(t is not None and t.scope == "local" and "." in path)


_POOL_ITEM = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]{0,63})(?::(\d+))?$")


def _pool_problem(value: list) -> Optional[str]:
    """blender.pool: one worker per line as worker:jobs (jobs 1-8); 2026-11-01 a pool typed as
    one line `slot-1:2,Slot-2:22,local:1,` was read as slot-1 with 1 job."""
    seen = set()
    for raw in value:
        for item in [x for x in re.split(r"[,\s]+", str(raw)) if x]:
            m = _POOL_ITEM.match(item)
            if not m:
                return (f"{item!r}: write worker:jobs, one per line (e.g. slot-1:2, slot-2:2, "
                        "local:1)")
            jobs = int(m.group(2) or 1)
            if not 1 <= jobs <= 8:
                return f"{item!r}: jobs must be 1 to 8 (2 per mini PC is the plan's choice)"
            wid = m.group(1).lower()
            if wid in seen:
                return f"{item!r}: {m.group(1)} is listed twice"
            seen.add(wid)
    return None


def check_value(f: Field, value: Any) -> Optional[str]:
    """Why `value` doesn't fit field `f` (None when it fits)."""
    t = f.type

    def num_ok(v, kinds):
        # v0.181.318: NaN and infinities never fit (a stored NaN broke every later read)
        return (isinstance(v, kinds) and not isinstance(v, bool)
                and not (isinstance(v, float) and not math.isfinite(v)))

    if t == "bool":
        return None if isinstance(value, bool) else "must be true or false"
    if t == "int":
        if not num_ok(value, int):
            return "must be an integer"
    elif t == "float":
        if not num_ok(value, (int, float)):
            return "must be a number"
    elif t == "str":
        return None if isinstance(value, str) else "must be a string"
    elif t == "enum":
        return None if value in (f.enum or []) else f"must be one of {f.enum}"
    elif t == "list":
        if not isinstance(value, list):
            return "must be a list"
        want = {"str": str, "int": int}.get(f.item_type or "")
        if want is str and any(not isinstance(x, str) or not x.strip() for x in value):
            return "must be a list of non-empty strings"
        if want is int and any(not num_ok(x, int) for x in value):
            return "must be a list of integers"
        if f.key == "blender.pool":
            return _pool_problem(value)
        return None
    elif t == "map":
        if not isinstance(value, dict):
            return "must be a table"
        want = {"str": (str,), "int": (int,), "float": (int, float)}.get(f.item_type or "")
        if want and any(not isinstance(v, want) or isinstance(v, bool) for v in value.values()):
            return f"values must be {f.item_type}"
        return None
    elif t == "table":
        return None if isinstance(value, (dict, list)) else "must be a table"
    if f.min is not None and value < f.min:
        return f"must be at least {f.min:g}"
    if f.max is not None and value > f.max:
        return f"must be at most {f.max:g}"
    return None


def schema_json() -> dict:
    from . import FORMAT, SCHEMA_VERSION
    from .role_rules import CATEGORIES, ACTIONS, HARD_DENIES, default_rules
    return {
        "format": FORMAT,
        "schema_version": SCHEMA_VERSION,
        "groups": GROUPS,
        "tables": [t.to_json() for t in TABLES],
        "fields": [f.to_json() for f in FIELDS],
        "roles": list(RULE_ROLES),
        "profile_roles": list(PROFILE_ROLES),
        "lanes": list(KNOWN_LANES),
        "role_rules": {
            "categories": list(CATEGORIES),
            "actions": list(ACTIONS),
            "defaults": {r: default_rules(r) for r in RULE_ROLES},
            "hard_denies": [dict(h) for h in HARD_DENIES],
        },
    }
