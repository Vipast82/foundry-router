# Development coordinator: sprint after sprint, each verified before the next

`foundry_coordinator` (in this repository, stdlib Python 3.11+) runs an
**approved queue** of development tasks. For every task:

1. it waits until the task's dependencies are complete;
2. starts a **fresh Kilo session** with the local coding persona;
3. runs the project's own **mechanical checks** on the committed code;
4. asks one **frontier reviewer** (through Foundry) to review the exact commit;
5. on failure starts a fresh **repair session** with the findings, within the
   attempt and budget limits;
6. runs **closeout** (summary, state files, push) and checks it again;
7. stops for **human approval** where the project requires it;
8. moves on to the next eligible task.

The model's own "done" is recorded but never used to advance. Results of the
first live pilot are in docs/COORDINATOR_REPORT.md.

## Architecture

```
approved queue ─► coordinator engine ──► Kilo (`kilo serve` HTTP API) ──► Foundry-Kilo-Local ─► Strata
     (operator)    states · store ·        fresh session per attempt           (strict persona)
                   locks · recovery        session-level permission rules
                        │
                        ├─► project adapter: task text, scope, checks, prompts, approvals
                        │      (generic profile, or a narrow adapter e.g. AnimalUprising)
                        ├─► project checks: done_check.py, gate verdict, Lune, verify.py ...
                        └─► Foundry: review persona (Foundry-Kilo-Review / -Deep-Review), work bindings,
                               budgets, usage, request log, Work tab
```

Three layers, kept separate:

| Layer | Where | Knows about |
|---|---|---|
| Engine | `foundry_coordinator/{states,store,engine,review}.py` | queues, dependencies, sessions, review lifecycle, retries, locks, approvals, recovery. No project names, paths, formats or commands. |
| Project profile + adapter | `projects/<id>/project.toml` (+ optional `adapter.py`) | repository, task source, rules, verification commands, prompts, approval and publishing policy, limits, exclusive resources |
| Foundry | `foundry_router` | personas, strict routing, budgets, usage, observability. Foundry never decides whether a task is done. |

A second game needs only a profile: `contrib/coordinator-pilot/fixture-game/`
is a complete example with no adapter code.

### Why not Kilo's Agent Manager or Goals as the coordinator

Checked against Kilo 7.8.8 (CLI + `@kilocode/sdk` 7.8.8 types, live calls):

- **`agent_manager`** is a tool the *model* calls; requests are relayed to the
  VS Code Agent Manager host (failure codes include `disconnected`,
  `host_error`). It isn't offered at all in a headless `kilo serve`. Useful for
  a person in VS Code; not a durable, unattended queue.
- **Goals** (`goal`, `goal_report` tools) keep one session working on one
  objective. Their own description: "Completion is your report, not
  independent verification." So: an execution aid, never a gate.
- **`task`** (subagents) can choose a model per helper, but when the model
  isn't found under the current provider it falls back to the **Kilo Gateway
  (paid credits)**. Set `enabled_providers: ["foundry"]` and
  `subagent_depth: 1` (Foundry's generated Kilo config now includes both).
- The supported **`kilo serve` HTTP API** does everything the coordinator
  needs: create a session with an explicit model, agent, metadata and
  permission rules; prompt it asynchronously; read its status, messages,
  pending questions and permission requests, child sessions; abort it. A
  session-level `deny` rule removes that tool from the model entirely. No GUI
  automation and no reading of Kilo's private storage.

Hermes Kanban was not needed.

## Lifecycle

```
QUEUED ─► READY ─► IMPLEMENTING ─► VERIFYING ─► REVIEWING ─► APPROVED ─► CLOSING ─► COMPLETE
            ▲          │   ▲            │            │           │          │
            │          │   └── CHANGES_REQUIRED ◄────┴───────────┼──────────┤
            │          └─► AWAITING_HUMAN (question / permission) │          └─► AWAITING_HUMAN (approval)
  any active state ─► PAUSED (operator, Foundry budget or pause) ─► back where it was
  any active state ─► CANCELLED            BLOCKED / FAILED ─► READY (operator)
```

Every transition is checked against `states.TRANSITIONS` and stored with its
evidence (`history PROJECT TASK` shows it):

| Transition | Evidence required |
|---|---|
| QUEUED → READY | every approved dependency COMPLETE (or pending only an approval the profile accepts) |
| READY / CHANGES_REQUIRED → IMPLEMENTING | session id, base commit, run id; workspace + resource + writer locks held |
| IMPLEMENTING → VERIFYING | the session is idle; head commit |
| VERIFYING → REVIEWING | a verification set at that head, every required check PASS |
| REVIEWING → APPROVED | a validated review naming exactly that head commit |
| APPROVED → CLOSING | required before-close approvals present for this revision |
| CLOSING → COMPLETE | closeout checks PASS, the review still valid, published (or policy none) |
| AWAITING_HUMAN → COMPLETE / CLOSING | an approval bound to the revision and artifact hashes |

**What blocks advancing:** any required check that is FAIL or UNKNOWN (a
missing tool is UNKNOWN, never PASS); a review that isn't APPROVED; an
APPROVED review that still lists blocker/major findings or missing evidence;
code changed after the review (only the profile's closeout-exempt files may
change); a missing required human approval; a failed or unverified push.

### Built-in checks (every project)

| Check | Fails when |
|---|---|
| `coordinator.history` | the task's base commit is no longer an ancestor of HEAD (history rewritten) |
| `coordinator.commits` | nothing was committed (evidence from an uncommitted copy doesn't count) |
| `coordinator.repair_changed` | a repair session committed nothing |
| `coordinator.commit_messages` | a commit lacks the task prefix (profile `commit.prefix`) |
| `coordinator.scope` | a file outside the task's scope changed. Scope is never widened. A changed file that `scope_auto_approve` covers gets its line before the revision is checked. |
| `coordinator.clean` | task files have uncommitted changes |
| `coordinator.unrelated_preserved` | uncommitted work that existed before the task was changed, or new stray files appeared. Not counted: the output files of the Studio run that a track's merge batch has going in this checkout (the names in `[studio_calls] outputs` for that sprint and the pictures the run logged), only while it runs; the coordinator commits them when it ends |
| `coordinator.published` | the remote branch doesn't equal HEAD after closeout |

Uncommitted work is never discarded. Work in the task's own files that existed
before the task blocks it before any session starts. A task's own leftovers
(a session that forgot to commit) are handed to the repair session.

### Sessions and recovery

- One fresh Kilo session per attempt and per closeout; one task per session.
- Each session is created with metadata `{project, task, run, phase, attempt,
  role}` and denies `agent_manager`, `external_directory`, `webfetch`,
  `websearch` and `doom_loop` (plus the profile's rules).
- **A session that has to finish is asked, not cut off** (v0.181.415). At the size line (`[limits]
  context_wrapup_margin_tokens`, measured every `context_guard_seconds`), and 15 minutes before
  `session_timeout_minutes` when it made progress, a working session gets one message: commit and
  report. Its running step ends first and the next one reads the message, so what the model has
  cached stays usable. A fresh session goes on from the commit, and no attempt is used. The turn is
  stopped, and then asked, only when the message cannot join it: the project is paused, the message
  could not be sent, the step has not ended after 10 minutes, or the size reached the hard stop. A
  session that writes the sprint's checks or waits for the look at its first model is stopped and
  goes on by its own rules. The Lead's own sessions are asked for their report at the size line the
  same way; their time limit is a plain one.
- Kilo sends `x-session-id` on every model call. The coordinator binds that id
  in Foundry before prompting, so every call carries project / task / run /
  role. Helper subagents are bound too, with their parent session.
- Operations that must not repeat (start a session, send its prompt, request
  a review, push) are keyed in the store. After a crash the coordinator
  resumes the session it already started instead of starting another (pilot:
  stopped after 4 ticks mid-implementation, restarted, one session).
- A session that disappeared (Kilo restarted) is retried in a fresh session
  without using up an attempt.

### Reviews

AnimalUprising profiles may also map `roles.planner` to a frontier persona and
configure a read-only Kilo subagent named `au-planner` using that persona. Each
BUILD/repair kickoff asks the Code worker to consult it once, then integrate
the advice and continue without a manual mode switch. The planner interprets
the existing approved plan; it cannot widen scope, waive gates, or approve
new queue entries. This is a model-executed delegation instruction, not a new
engine planning phase or a guarantee that a worker invoked the helper. Helper
sessions remain observable through Kilo and Foundry; mechanical checks and
exact-commit review still control advancement. Profiles without a planner
mapping keep their existing behavior.

One reviewer per attempt (`roles.reviewer`, or `roles.deep_reviewer` when a
task tag matches `review.deep_when`). No duplicate reviews from several
models. The packet holds the task text and scope, the commits, the diff
(capped), the verification results with evidence pointers, the project's
extra evidence and the operator instructions that were delivered for the
sprint (known secrets, token shapes and e-mail addresses taken out; they
go to the reviewer's provider with the rest). The system message names the ids of
those instructions, so a copy elsewhere in the packet does not count as
one. The notes the coordinator writes when a sprint is unblocked or
allowed to go on, and answers to its questions, are not among them. The
result must be JSON with `sprint_id`,
`reviewed_commit_sha`, `verdict` (APPROVED | CHANGES_REQUIRED | BLOCKED),
`findings` (severity, file, line, message), `evidence_inspected`,
`missing_evidence`, `required_repairs` and `residual_risks`. It is rejected
unless it names this task and **this exact commit**. Paths outside the
repository are dropped. Two invalid results block the task. Reviewer text
goes to the repair session as advice, never as permission to change scope.

A review is reused for the same commit: a repair that changes nothing doesn't
buy a second paid review.

### Budgets and refusals

The coordinator never counts a Foundry refusal as a failed attempt:

| Foundry category | Coordinator |
|---|---|
| `budget` | PAUSED until the reset (`reset_seconds`), then resumes on its own (`limits.auto_resume_after_budget_reset`) |
| `pause` | PAUSED until an operator runs `resume` |
| `route` | PAUSED, retried after 5 minutes |
| `config`, `auth` | BLOCKED: a person fixes the setup |

Budgets are enforced in Foundry, atomically, for every call, at account,
backend, client, persona, project, sprint (`work_task`), attempt (`run`), role
and session level (docs/BUDGETS.md). The coordinator's own limits come on
top: `max_attempts`, `max_sessions_per_task`, `max_review_calls`,
`max_task_minutes`, `session_timeout_minutes`.

**A session's context limit follows the router.** The coding client hands a session off when
it nears the limit its config names for the persona (`provider.<id>.models.<persona>.limit`), and
the coordinator's own handoff reads the same file. Before the coordinator starts a sprint's
session or a Lead's (not a helper's), it asks the router for the persona's window and output cap
(at most every ten minutes) and sets the file's value when the two differ (event
`context_limit_updated`). The router gives a figure for a strict persona and for one with a
context window set; for any other persona the window moves with the backends that are up, and
the file is left alone. Nothing else writes that value,
so an older one does not come back. The client reads its config when it opens a folder, so its
instance for that checkout is dropped once: at once when no other session works in the folder,
else before the first later session that finds it free (`context_limit_reloaded`). A track's
file is made from the main checkout's, so both are set. A file that names no limit for the
persona gets none, an older router that gives no figure changes nothing, and a lane on another
machine is not covered.

**A track's first checkout.** `tracks start` gives `git worktree add` an hour (the first
checkout of a game with many gigabytes of files takes minutes). A folder that is there already, from a start
that was cut short, is taken only when its checkout is whole: on the track's branch, with no
index lock, and with no tracked file missing from the folder. A folder with nothing but missing files is
finished first. Anything else is refused with what to do, and no track is recorded.

### Locks, isolation, fairness

Existing work blocks a task by default. To resume an explicitly approved handoff,
repeat `queue approve ... --adopt-existing RELATIVE_PATH` for each dirty file the
operator authorizes that task to finish. Only dirty files already in the task's
declared scope qualify. The coordinator stores original bytes and SHA256 hashes
under its state directory, outside the coding workspace; queue approval and the
handoff record are saved atomically. Before the first session starts, the revision,
scope, original files and backup bytes must still match. Changes block execution.
Unselected task files still block; unrelated work remains hash-protected. Adoption
does not accept old screenshots, waive a gate or widen task scope.

Shared closeout exemptions permit commits without claiming pre-existing unrelated
work. The engine checks unchanged baseline files separately, so an existing asset
ledger cannot force another sprint to commit it; modifying that baseline still
fails preservation. New or task-owned uncommitted closeout files still fail CLEAN.

- A task holds `workspace:<path>` from start to completion, plus the
  profile's exclusive resources (e.g. `studio:victor-workstation`,
  `rojo:34872`) and one global writer slot while a session writes.
  The writer cap is the live `[automation] max_agents` setting (default 1:
  one implementation writer across all projects); `--max-writers N` overrides
  it for the process. `max_agents = 2` in the profile's `[automation]` table lets
  one Studio-free track sprint (a worktree, no Studio or Rojo) run beside the
  main sprint; its Studio checks run at merge time. A value set from the chat or
  CLI survives a restart, but a later edit of the profile's own value wins.
  A sprint whose session waits for the Studio run it asked for (the run is under way, or it
  waits for Studio or a slot) keeps its writer slot and is counted like any other. With
  `max_agents_skip_gate_waits = true` (off by default; the setting of the sprint's own
  project) it is not counted while it waits:
  another sprint may start meanwhile. When the run is back its session goes on at once, so
  for a while more sessions than `max_agents` can be at work, by at most the number of runs
  that came back (with `max_agents` 1 the main checkout's next sprint also waits for a track
  that started during a gate). In both positions the cap is by count, whatever seat is free:
  no sprint's session takes a new seat, neither a new sprint's nor the next one of a sprint
  already begun (a seat is given back at the end of every session), until the count is under
  `max_agents`. So the
  setting can be changed while sprints are at work: switched off with more at work than
  `max_agents`, no session is stopped. When `max_agents` is lowered to the number at work or
  below it, by hand or by the budget mode "save all", a sprint waits even if a lower seat is
  free, the main checkout's included; v0.181.388 could start it. The seat of a session that
  idles in a paused project counts as well.
  The caps on Claude sessions and on the GPU are their own locks, and the router's agent
  assignments their own count; all are the same either way.
  (v0.181.389 to v0.181.394 did not count such a sprint and had no setting for it.)
- **Throughput (audit 2026-10-28, E).** The paid review call runs on the review
  pool, not the tick (a note says "code review in flight"; an answer within
  `inline_check_wait_s` is applied in the same tick). While Lune runs, the review
  starts once done_check and the gate binding pass (`[automation]
  review_beside_checks`, default on, not the fast lane); a revision that then
  fails its checks drops that review (`early_review_discarded`) and is reviewed
  again. A Studio-free track merge gate runs as a background check (kind
  `merge`); main sessions wait for it. A merge gate tooling fault (runner ended
  without a verdict, ERROR/UNKNOWN) clears a stale `runner.lock` and retries
  twice (60 s, 120 s) before the track fails (`track_gate_retry`).
- **Restart safety.** Lune and done_check run in a Windows job object with
  KILL_ON_JOB_CLOSE (`procjob.py`; elsewhere a process group, PDEATHSIG on Linux)
  and a pid file under `<state>/procs/`, so they die with the coordinator and a
  leftover is killed at startup. Each run writes its own log
  (`au.lune.<time>-<id>.log`). Finished done_check and gate-binding rows are kept
  in `<state>/check_cache/<project>.json` by (task, kind, head, input key), so a
  restart reuses them. The studio_gate runner stays detached and is adopted by pid.
  The heartbeat's `checks` list (empty) and `checks_running` (false) mark a safe
  point to restart; `reviews_running` counts review calls in flight.
- **Kilo polling.** `state()` reads status first and, when idle, only the newest
  messages (`GET /session/{id}/message?limit=2`); the full transcript is read once
  per finished turn for token totals. The context guard reads the last 6 messages.
- **Parallel tracks (Team Lead, 2026-10-22; `foundry_coordinator/tracks/`).**
  `tracks analyze PROJECT` reads every sprint plan and prints which sprints can
  run side by side (needs: studio, blender, audio, images, gpu, backend; explicit
  dependencies and shared files make sprints serial, except the append-safe
  ledgers in `[automation] track_append_safe`). `tracks propose`, `tracks start
  NAME SPRINT...` / `--plan ID`, `tracks stop`, `tracks merge`, `tracks status`
  and `tracks set-max-agents N` drive the same manager the chat and the
  Automation page's Tracks tab use. A track is a git worktree at
  `<workspace>/.tracks/<name>` on branch `track/<name>` (cut from the profile's
  branch); its sprints are queued on it and run there with no Studio/Rojo names
  in their exclusive resources (the `blender` / `gpu` rows from their needs
  instead) and the fast lane off. The main sprint counts first against
  `max_agents` (a track takes writer slot 1 and up). A finished track merges at
  a quiescent point of the main sprint only (no live main session): rebase onto
  the branch, fast-forward, the project's checks on the merged files in the
  main checkout (the studio_gate runner under a Studio lease when the track
  needs Studio: admitted after `studio_idle_minutes` without a main Studio tool
  call, no main request pending, bounded by `studio_track_max_minutes` and never
  interrupted), `track_merged`, worktree removed (branch kept). The merge
  commits count as the coordinator's for the main sprint's scope checks.
  When the Studio batch is red after the merge landed, the track fails and the red
  sprints are repaired on main (`merge_red_repair`). Since v0.181.423 such a track ends
  by itself (`tracks/settle.py`, event `track_settled`): it becomes `merged`, with the
  note `settled`, when all of its sprints are complete again and on main, the sprint that
  verifies one it owes has run since, and main holds the end of its branch. It is looked at once a
  minute, at most three end in a round, and one line in the daily digest names them. Its
  folder then goes like any other one that stayed (`clean_sprint_folders`); the branch
  and the commits stay. A track that failed for another reason stays failed.
  A planned track that never started ends the same way (v0.181.424) once all of its sprints
  are COMPLETE and on main, done elsewhere: an hour after it was made at the earliest, and only when its
  branch and its folder hold nothing that main does not (for an agent lane, its slot must
  have answered just before). Its slot is free again. When there is something, the track
  stays planned: the Tracks tab says what (*Left over*), the digest names it once a week, and
  the upkeep and the clean-up of a slot it has for Studio only no longer wait for it (the slot
  stays assigned to it, so no other track gets it). An agent lane keeps its slot busy. A
  rebase conflict opens a decision whose default (after
  `decision_timeout_minutes`) is "stop this track". Studio holds and leases are
  journaled (`resource_journal`); the Tracks tab shows the timeline.
- Resource names are global. Two projects that name the same Studio contend
  for it (in the pilot, AnimalUprising waited for the fixture game's Studio
  lock).
- Projects take turns (round robin). Every row carries its project id.
  Evidence and reviews are looked up by project, task and revision together,
  so one project's review never counts for another (tested with two
  byte-identical repositories that share a commit id). Cross-project
  dependencies are refused. Two profiles on one workspace are refused. A
  session id can't be re-bound to another project in Foundry.
- Unrelated approved work continues while a task waits for a person, as
  long as the dependencies allow it and the waiting task has closed (after-close
  approvals release the workspace).

### Automation policy (`[automation]`, revamp B5-B13)

One validated table (`foundry_coordinator/automation.py`) with every revamp knob;
the Foundry-Router GUI edits it. All keys are optional; the defaults are what
Victor decided on 2026-10-21.

| Key | Default | What it does |
|---|---|---|
| `helpers` | `"on_demand"` | No proactive lane runs; a helper starts only from the primary's `helper_requests` (consumer recorded). `"proactive"` restores `[lanes]`. |
| `helper_git_measure` | `true` | A delivered result is "used" only when a later commit touches a path of its proposal (`helper_units.git_used`). |
| `helper_lane_misses` | `2` | Proactive mode: unused results in a row that turn a lane off for the task. |
| `subagents_allowed` | `["explore"]` | Kilo `task` subagents a session may spawn; all others are denied (appended last). |
| `scope_auto_approve` | GateRunner `EXPECTED_BOOT`/`MOUNTED_TESTS` rows, `docs/progress/{task}_gate.json`, `default.project.json` mappings for plan files | Harness lines the coordinator adds to a sprint's file list itself (`SCOPE_REQUEST` channel, `scope.py`). |
| `scope_unlisted_default` | `"deny"` | Any other file: `"approve"` grants it at once, without a question; `"deny"` opens a `scope_request` decision with that default. So is a pattern in a named folder below the evidence or progress folder (`docs/evidence/AB-1/*.png`; also below `[roblox] evidence_folder`). Any other pattern, or a whole folder, is always a question; secrets, git's own files, hooks and the agents' settings are never granted. Keys, sign-in files, editor and tool settings and build workflows (`.claude/*`, `.mcp.json`, `.vscode/*`, `.github/workflows/*`, `*.pem`, `.npmrc` and the like) are always a question, with `"deny"` as its default. |
| `decision_timeout_minutes` | `30` | A decision with a recommended option applies it after this (authority `timeout_default`, journaled, `operator_notice`). Defects never time out. |
| `no_progress_sessions` | `2` | Sessions in a row with no commit, verified delta or plan step before a no-progress stop (infra sessions don't count; an operator resolution resets). |
| `auto_heal_retries` | `2` | Deterministic retries of a tooling / infra stop (per head and class) before a lead case; the same class and signature is also capped at three times this in six hours whatever the head. A fault that can be seen (Studio with the TEST place, the router's `/health`) is not retried into: the task waits until it is back, checked every minute, with nothing restarted, counted or charged. |
| `budget_renewals_per_day` | `1` | A sprint out of sessions, attempts or review calls gets every counter back to its base room by itself this many times a rolling day, only if a plan step was ticked since its last renewal (`budget_policy.py`; ledger rows `renewal:<counter>:<key>`, notice `budget_renewed`). Otherwise the stop goes to the Lead and the owner as before. `0` = never. |
| `task_minutes_auto_extend` | `true` | A sprint over `limits.max_task_minutes` that ticked a plan step since its last extension gets minutes of its own: what its open steps need at its own pace, at most the limit again per day (task data `task_minutes_extra`, notice `time_extended`). The project limit is not changed. `extend-time PROJECT TASK --minutes N` is the owner's own grant, live. |
| `kilo_restart_drain_minutes` | `60` | While the Foundry Client has a Kilo restart pending for a safe point (its resource watch found Kilo over `resources.kilo_restart_gb` with free RAM under `resources.kilo_restart_free_gb`, or a config reload), no new implementer session starts, for at most this long, so the running ones end and the restart happens. `0` = never hold starts. |
| `push_chunk_mb` | `1500` | A closeout push that would send more than this is sent in chunks in the background (see "The repository"). `0` = never chunk. |
| `count_pins` | `[]` | Tests that pin a count, one per line: `file :: regex with one group :: glob[ :: regex]`. Empty = the project's built-in list. |
| `plan_check` | `warn` | `warn`, `block` or `off`: the plan check before a sprint's session starts. |
| `slot_keep_fresh_hours` | `4` | While a remote Studio slot is idle, the main branch is pushed to its bare copy this often, in the background, so a lane's first push only sends what the lane added. `0` = never. |
| `slot_disk_alert_pct` | `80` | Alert once a day per slot when its disk is this full (read every ten minutes, in the background). `0` = no alert. |
| `slot_cleanup` | `true` | An idle remote slot is cleaned up once a day and after a sprint on it ended (see "The clean-up of an idle slot"). Off = nothing is removed. |
| `slot_history_days` | `21` | Days of history a slot keeps when the clean-up shortens it (at least 1), never less than back to the start of every open sprint. |
| `slot_cleanup_evidence` | `false` | On: the clean-up also leaves finished sprints' files under `docs/evidence` out of a slot's checkout. Off: every file stays, and Studio's checkout, when it was thinned before, is made whole again; the Blender checkouts stay as they are found (v0.181.424). |
| `clean_sprint_folders` | `false` | On: the folders of finished sprints that stayed in `.tracks` are removed, one at a time, when the main branch holds all of their work (see [STORAGE.md](STORAGE.md), "Clean-ups"). Off = they are only listed on the router's Storage page. |
| `slot_tool_sources` | `[]` | Tool sources (owner/repo, as `rokit.toml` writes them) a slot may install from beside the ones it has used. See "The tools a slot installs" under Slot upkeep. |
| `retry_after_upgrade` | `true` | When a new release starts running: a blocked sprint whose open Lead case is of the class coordinator has that case cancelled and is tried once on the new code, and a sprint the crash guard held under the old release goes on. Off: neither is done; the case takes its usual route, and the held sprint waits until you resume it (the board says so, and one notice of the kind `hold_kept` is raised). Neither is done while the project is paused; both are when it goes on. `self_heal_rerun_after_upgrade` and `self_heal_reverify_fixed` are other rules with switches of their own. |
| `full_copy_check_days` | `7` | How often git reads the whole history of the game on the machine that holds the full copy (see "Which machine holds the whole history"). `0` = never. |
| `max_agents_skip_gate_waits` | `false` | On: a sprint that waits for the Studio run it asked for is not counted against `max_agents`, so another may start meanwhile; when the run is back more sprints than `max_agents` can be at work for a while. Off: it is counted like any other. Changing it stops no session at work. |
| `slot_auto_fill` | `false` | A free Studio slot starts work by itself (see "Keeping the slots busy"). Off = the status board only says what would start. |
| `slot_auto_fill_minutes` | `5` | A slot must have been free this long before something is started on it. |
| `order_deps_early` | `false` | With `slot_auto_fill`: a sprint may start before a dependency its plan marks `(order)`, when nothing else is ready and the two plans share no file. |
| `merge_window` | `false` | A lane merge waiting in stage `wait` is timed from `merge_window_since` (stamped once when it starts waiting, not reset when its reason changes). After `merge_window_minutes` the main line yields to it at its next session boundary, for at most `merge_window_hold_max_minutes`; then the main line goes on, with one `merge_window_expired` notice, and the lane cools down for `merge_window_cooldown_minutes`. A gate or Studio batch that waits stays with the landing drain. Off = the landing drain as before (`landing_drain_minutes`). See `docs/NATIVE_OPERATOR_HELPERS.md` 1. |
| `merge_window_minutes` | `10` | With `merge_window`: the wait before the main line yields. |
| `merge_window_hold_max_minutes` | `25` | With `merge_window`: the longest one hold lasts. |
| `merge_window_cooldown_minutes` | `60` | With `merge_window`: after an expired hold, how long before the lane may hold again. |
| `standing_budget_orders` | `false` | Allows standing orders of kind `standing_budget` (`orders add PROJECT standing_budget --sprints A,B ...`): a named sprint out of sessions or attempts gets its budget back, and one over its minutes gets the order's minutes, only with progress since the order's last grant (a plan step ticked or a scripted Studio gate PASS). It acts before the stop, so the Lead spends no calls, and it puts back a sprint already stopped on a budget limit. Caps: `per_day`, `gap_minutes` and `total` per sprint. Every grant is a `standing_budget_granted` digest notice. See `docs/NATIVE_OPERATOR_HELPERS.md` 2. |
| `planned_lanes` | `false` | Lane plans (`tracks plan PROJECT LANE SPRINT... --after A,B [--slot any\|ID] [--then-approve T:DEP]`) start by themselves on a free slot once every `--after` sprint is COMPLETE and its lane merged, and each plan is on the project branch. Works with `slot_auto_fill` off. `tracks plans` shows what each waits for. See `docs/NATIVE_OPERATOR_HELPERS.md` 3. |
| `merge_red_repair_slot` | `false` | With `merge_red_repair`: a red merge Studio batch's reopened sprints go on a repair lane `<lane>r` on a free slot (the failed lane's slot first) instead of the main queue, unless a sprint is workstation-only, no slot or seat is free, or a plan shares a file with other open work. See `docs/NATIVE_OPERATOR_HELPERS.md` 4. |
| `lane_drift_check` | `false` | Every `lane_drift_every_minutes` (`60`) a running lane at least `lane_drift_min_behind` (`25`) commits behind is trial-merged with the project branch (`git merge-tree`, no ref changes; a slot lane from its fetched mirror). Conflicts outside memory, union files and count pins queue one next-session note telling the lane to merge the branch now. See `docs/NATIVE_OPERATOR_HELPERS.md` 5. |
| `lane_drift_every_minutes` | `60` | With `lane_drift_check`: how often each running lane is checked. |
| `lane_drift_min_behind` | `25` | With `lane_drift_check`: commits behind before a trial merge runs. |
| `served_model_alert` | `true` | Alert (class `watch`) when a working sprint session is served by a route that is not the first of its persona, with which route of how many and what the router says about the routes above it. One alert per session and route. In a saving budget mode a fall that the mode's cutoff caused is logged, not alerted. |
| `second_look` | `false` | A second reviewer, neither an author nor the Lead, judges every lowered test expectation before a sprint is approved (see "A second look at lowered expectations"). |
| `second_look_persona` | `""` | Its persona. Empty: the project's deep reviewer, else its reviewer. |
| `review_product_only` | `false` | A code review sends a sprint back only for a fault of the product, a change outside the task or a test that proves nothing (see "What a review may send back"). |
| `blind_review_percent` | `0` | Of 100 approved reviews, how many are reviewed once more by a reviewer that is not told of the approval. |
| `blind_review_persona` | `""` | Its persona. Empty: the project's own reviewer. |
| `split_sprints_above` | `0` | Source lines. A sprint planned above it is split before its first session (0 = off; see "Smaller sprints"). |
| `split_sprints_persona` | `""` | The persona that estimates and splits. Empty: the project's deep reviewer, else its reviewer. |
| `picture_review_ends` | `false` | A picture review ends after two fix rounds; what is left goes to the owner with yes or no. |
| `work_examples` | `"off"` | `off`, `record` or `on`: a worked example from an earlier sprint in a building session's first prompt (see "Worked examples"). |
| `work_examples_personas` | `[]` | Only for sprints built by these personas. Empty: all. |
| `memory_choice` | `"files"` | `files`, or `words_files`: how the notes of a session's first prompt are chosen (see "Notes and search"). |
| `session_search` | `false` | Building sessions can search the project's worked examples and notes (see "Notes and search"). |
| `checks_first` | `"off"` | `off`, `trial` or `on`. A code sprint's first session writes the sprint's checks; they are read once and recorded before the build, and with `on` the sprint is done only when they pass (see "Checks first"). |
| `checks_first_persona` | `""` | Who reads the checks. Empty: the project's reviewer. Never the persona that wrote them. |
| `checks_first_files` | `[]` | Files that are a sprint's checks, as patterns (`{task}`, `{task_}`). Added to what the project's adapter knows itself. |
| `checks_first_command` | `[]` | For a project that is not a Roblox game: the command that runs a sprint's new checks. It must fail before the build, and with `on` it must pass at the commit that goes to the review. |
| `progress_limits` | `false` | A sprint goes on while it makes progress; when nothing moves, or at the ceiling, it asks the owner. |
| `progress_ceiling_sessions` | `60` | Building sessions after which a sprint asks the owner even when it still moves (0 = never). |
| `gate_faults` | `false` | Red Studio rows run once more, unchanged; sync faults are repaired first; flipping checks get an owner. |
| `player_walk` | `false` | A model plays the game as a new player and a second one reads its pictures. |
| `player_walk_every` | `25` | Finished sprints between two walks (0 = only on request and before a milestone). |
| `player_walk_milestones` | `[]` | Sprints (ids or patterns) that wait for a walk with no Critical or High step open. |
| `player_walk_reset` | `""` | The game's Luau file that empties the test player's saved profile. |
| `player_walk_minutes` | `90` | Play time of one walk at most. |
| `player_walk_persona`, `player_walk_reader` | `""` | Who plays and who reads. Empty: the project's personas that see pictures. |
| `replay_set` | `false` | Keeps past reviews with a known fault, to compare two personas or two sets of rules (see "The replay set"). |
| `replay_cases`, `replay_runs` | `30`, `3` | How many cases it holds (3 to 100), and how often each side answers each case (1 to 10). |
| `fixed_tasks` | `false` | Keeps small test tasks from finished sprints, to see whether a help really helps (see "Fixed test tasks"). |
| `fixed_tasks_count`, `fixed_tasks_times` | `30`, `3` | How many tasks are kept (12 to 100), and how often each side does each (1 to 10). |
| `fixed_tasks_minutes`, `fixed_tasks_attempts` | `30`, `3` | Working time of one try (5 to 180 minutes), and how often it may hand in (1 to 5). |
| `short_rules` | `false` | The sessions read `docs/rules/short/` in place of the long rule files of the same name (see "Short rules"). |
| `broken_lines` | `0` | Lines of a finished sprint broken in a copy, to see whether a fast test notices (0 = off, at most 10; see "Testing the testers"). |
| `picture_labels` | `0` | Past judged pictures you label, to learn how often the picture reviewer is right (0 = off, at most 300). |
| `quality_records` | `false` | Keep what served each ended session and what became of each review finding, for the Quality tab (see "Quality records"). It changes no decision. |
| `pause_when_paid_models_out` | `false` | When every paid route of a sprint's persona is out (each account unavailable or at the backend's cutoff), the sprint waits for the earliest reset the router reports instead of running on the local model; no attempt is used. Off = it falls through to the local model as before. |
| `budget_mode` | `normal` | `normal`, `save_claude` or `save_all`: one switch over the agent caps and the usage cutoffs (see "Model watch and the budget mode"). |
| `save_claude_agents` | `1` | Saving modes: Claude sprint sessions at once. |
| `save_claude_cutoff_pct` | `75` | Saving modes: the highest cutoff Claude's backend gets in the router. `0` = leave it. |
| `save_all_agents` | `1` | `save_all`: sprints at once (never more than `max_agents`). |
| `save_all_cutoff_pct` | `75` | `save_all`: the highest cutoff every other backend with a cutoff under Router settings gets. `0` = leave them. |
| `infra_wait_notice_minutes` | `30` | One alert (class `watch`) per outage after this long, naming every sprint waiting on it. `0` = no alert; the wait stays. |
| `lead_hard_max_calls` | `8` | Absolute lead calls per task; delegation never raises it. |
| `lead_report_repairs` | `1` | Invalid lead reports sent back into the same session. |
| `infra_retry_max` | `5` | Free infra retries in a row; then an ordinary attempt (and one operator notice for a failing preflight). |
| `infra_backoff_seconds` | `60` | First infra retry delay; doubles, capped at 15 min. |
| `preflight` | `true` | Kilo / endpoints / adapter checks before a session starts; a failure costs nothing. |
| `preflight_endpoints` | `[]` | `"name=tcp://host:port"` or `"name=http(s)://..."` (Rojo, the local model...). |
| `context_ceiling_tokens` | `160000` | A session above this that stopped before DONE hands off to a fresh one (free). |
| `memory_delta` | `true` | Memory blocks reach a session once, then only changed paragraphs. |
| `transcript_poll_seconds` | `120` | Lane transcript ingest interval (an explicit `[lanes]` value wins). |
| `generic_checks_cache` | `true` | Reuse the per-tick coordinator checks while HEAD / tree / inputs are unchanged. |

**Whose commit it is.** A commit that names someone else, was made while the sprint's session had the checkout, and changes files outside the sprint's list needs an answer when no record says who made it. The Lead answers first. When it is off, gives the question back, or may have made the commit itself, the sprint's code review judges the change as part of the sprint: the commit stays, it is in the review packet with the sessions' git commands, and an unclear answer counts as the sprint's. In this one case the file list is weaker than elsewhere: the change passes the scope check and only the review decides about it. The answer and its reason are on the sprint's page under Decisions, where the owner can change it until the sprint is complete. The owner is asked only in a project without a code review, or about a file only a person may give (secrets, git's own files, hooks, keys, the agents' and tools' settings, build workflows). A changed answer after the last check sends the sprint through its checks once more.

### Standing orders and the watch log (`orders.py`, `watchlog.py`)

A standing order is an owner's order that runs as a rule until its end condition is met,
then reports. Three kinds:

| Kind | What it does | Ends |
|---|---|---|
| `keep_going` | One sprint. Whenever it stops (BLOCKED / FAILED) on anything but a decision that is the owner's, the order puts it back: over its minutes, more minutes sized from its open plan steps; out of sessions, attempts or review calls, a budget reset; anything else, an unblock that tells the next session what stopped it. At most one action every `gap_minutes` (20) and `per_day` (8) a day; past that, one alert and nothing until the next day. | The sprint is COMPLETE. |
| `pause_all` | The project pause: no new session starts; running sessions finish their turn. | A time (`minutes`), or the reset of a backend's usage window (`reset`: `claude`, `gpt` or a backend name; the time is the one the router reports when the order is given). The project is resumed, unless someone else paused it. |
| `claude_agents` | `resources.claude_agents` held at `n`, re-applied every tick so a settings deploy does not undo it. | A time, or when cancelled; the old value is put back. |

An order never acts while a product decision or something only a person can do is open,
while the project is paused, the sprint is held, the Lead has a call in flight on it, or
it is waiting out an outage by itself. Give, list and cancel orders in Automation ->
Orders, or with `orders add|list|cancel`. "More minutes for a sprint" on the same tab (CLI
`extend-time`) is the owner's own grant of active minutes to one sprint, live.

Events: `order_added`, `order_action` (each thing an order did, with what stopped the
sprint), `order_done`, and the notices `order_done` / `order_capped` (alert class `watch`).

The watch log is one dated line per thing the coordinator did by itself and why
(self-repair, auto-heal and outages, budget renewals, time extensions, orders, holds,
Studio reservations, pauses, settings applied, Lead cases opened, sprints parked), and per
state change someone other than the engine made (an operator's unblock with its
resolution). It is plain text in `<state dir>/watch-log/<YYYY-MM>.md`, appended once a
minute; `log [--lines N]` prints its end, and the Orders tab shows the last lines.

### The status board (`board.py`)

`status --board` and Automation -> Status show one board per project, rebuilt each
heartbeat from the coordinator's store:

- **Seats**: the workstation's main line, every configured slot, every lane without a
  Studio. A busy seat has its sprint, state, phase, minutes in that state and what it is
  doing; an idle one says why, and an unbound slot names the queued sprints that could
  start on it now (never a `workstation_only_sprints` one).
- **Stopped**: each BLOCKED / FAILED / PAUSED / AWAITING_HUMAN sprint, for how long, why,
  and the open sprints that wait on it directly or through others, the most held-up first.
- **Open decisions** (whose, and when each answers itself), **done** in the last 24 hours,
  the **standing orders**, and the **machine** (RAM where psutil is installed).

The page adds the models the router served in its last 100 requests and how many of those
fell to a later route. Read-only; a part that cannot be read is listed under "not read".

### The crash-loop guard and the check after an outage (`crashguard.py`, `selfheal.py`)

The Foundry Client restarts a coordinator whose heartbeat goes quiet. When one step of a
tick hangs, every new process walks into the same step. The engine names each step it
enters (a task's step with its project, task and state; its own passes: tracks, the
self-repair sweep, the prep queue, each after-tick hook), and the workspace's git runner
names the command it is in. The keep-alive thread writes `<state dir>/current-step.json`
once a step has run 30 seconds: the step, how long, the keep-alive label covering it, how
long it has gone without cover, the last command. The file goes when the step ends.

At the next start a leftover file is the step the last process died in. It counts only if
it had gone 90 seconds without keep-alive cover (a hang the client restarts; a covered long
verify cut short by a deploy does not count). The same step twice in a row raises one
alert (class `watch`) with the step, the label and the command, and a task's step is
skipped: the task is held (owner `crash_guard:<release>`) until another release runs (with
`self_heal` and `retry_after_upgrade` on, in a project that is not paused) or it is resumed
by hand. A pass of the coordinator's own cannot be skipped; the alert says so.
Events: `crash_guard_seen`, notice `crash_loop`.

When the router stops answering the control channel for 20 seconds or more and then
answers again, every project is swept at once and again after the dead-session grace, so
a session the outage killed is restarted within a few minutes. One notice (`router_back`)
then says how long the router was away, each live session with what Kilo reports for it,
what was restarted, and what is still not right.

### Visual rounds that end, and findings that clash (`visual_approval.py`, `clash.py`)

**One complete list.** A large frame set is reviewed in batches, and a batch with a finding
used to send the sprint back before the other batches were looked at, so each round found
the next batch's problems (POL-7: three and more rounds a day). After `[approval]
visual_full_list_after_rounds` fix rounds (default 2, on the Automation page; `0` = from the
first review) every batch of the revision is reviewed first: a batch's findings are held
(`visual_findings_held`), the next batch follows, and when every frame has been looked at
one list goes back (`visual_full_list`). Its first line tells the fix session that the
list is complete and that it must re-capture every frame named and check each new capture
against its finding before it ends. A set that fits one batch gets the same instruction.
What is held belongs to one revision: a new commit starts a new review from the first
batch. The judge (`visual_rounds_before_judge`) rules on the findings as before; the
instruction line is added after it.

**A finding that forbids what another one needs.** When the visual review sends a sprint
back, its revision and findings are kept. When a code review then asks for changes, each
of its findings that forbids touching a file ("must not edit", "out of scope", "belongs to
a completed sprint", "revert the changes to") and names a file changed since that visual
round is a clash: the visual fix needed the file, the review forbids it. The sprint stops
once, BLOCKED with class `findings_clash` and both findings in the blocker (with the Lead
on: a Lead case), instead of sending the review's findings to the implementer to undo the
fix. The answer is the unblock's resolution, which rides into the next session. The same
files clashing again are not asked about again. A review that only mentions a file, or
forbids one the visual fix did not touch, changes nothing.

### The repository: big pushes, count pins, plan checks (`pushjob.py`, `tracks/pins.py`, `plancheck.py`)

**A push too big for one go.** Before a closeout push the outgoing size is measured (what
HEAD has that the remote branch and the `foundry-push/*` staging branches lack). Over
`push_chunk_mb`, or after a plain push the remote refused for its size, the push is chunked:
commits along the branch's first-parent line are grouped so each group is under the limit,
each group's last commit is pushed to `refs/heads/foundry-push/<branch>-<n>`, then the branch
itself. It runs in a background thread; the closeout stays in its push wait ("pushing in
chunks: 3 of 13 sent") and finishes on the retry that finds the remote at the head. After
it the staging branches are deleted, and so is any older `foundry-push/*` branch whose
commit is already part of the pushed head; one that is not is left and named. A restart
loses nothing: what is already on a staging branch is not sent again. One commit bigger
than the limit cannot be split and is pushed on its own. Events `push_chunked`,
`push_chunked_done`, `push_chunked_failed`.

**Count pins.** A test that pins a count ("54 services loaded, 29 driven") is edited by
every lane that adds one of the counted things. A pin is a line of `count_pins`:

    tests/GateRunner.lua :: Boot complete — (\d+) services loaded :: src/server/Services/*.lua
    tests/GateRunner.lua :: loaded, (\d+) driven by :: src/server/Services/*.lua :: :Update\(

The count is the number of files the glob matches, or with a fourth part the number of
those whose text matches it. At a lane merge:

- a conflict hunk in a pin's file whose two sides are equal once the pinned numbers and
  `--` comment lines are left out resolves itself (both sides' comment lines are kept); a
  hunk that differs in anything else stops as before, for the Lead repair or a person;
- after the lane holds master every pin is set to the real count and, when one changed,
  committed on the lane (`<sprint>: count pins set to the real counts (53 -> 55)`) before
  the merge gate reads it. Event `count_pins_fixed`. A count that cannot be taken (the
  folder is not there) never overwrites a pin.

The AnimalUprising adapter carries its seven pins (GateRunner's boot numbers, MapV2Pacing,
MatchReset); the setting replaces them.

**The plan check.** Before a sprint's session starts its plan (`docs/progress/<ID>_PLAN.md`)
is read once per version of the file:

- every repo path it names in backticks exists, outside its own file list and its own
  outputs (a path with a placeholder is not judged). A wrong folder gets a hint:
  "`docs/evidence/FIN/map/overview.png` does not exist; docs/evidence/FIN-0/map/overview.png
  exists";
- every sprint its "Depends on" names exists ("FIN-5a: no such sprint; did you mean
  FIN-5a1?");
- a run table (an `Id` column with Difficulty / Seed / Length) agrees with the plan's own
  step lines and JSON blocks for those ids ("CQc: the table says seed 31415926, its step
  says 20261016").

`plan_check = "warn"` writes the findings as an event (`plan_check`, in the watch log) and
the sprint starts. `"block"` stops the sprint with the findings as its blocker, once per
version of the plan: fix the plan, or unblock to start with it as it is. It ships on
`warn`, because a plan may name a path on purpose that one of its steps creates.

### Slot upkeep (`slotkeep.py`)

Three things a watch session did around the Studio slots. None of them runs on the tick
thread (a slot behind ssh can take 15 s to refuse, a push an hour): the tick starts one
worker per slot at a time, the worker only runs commands, and the next tick writes the
events.

- **The copy stays fresh.** While a remote slot is idle (no live lane bound to it, its lock
  free) the main branch is pushed to its bare copy as `slot/_keep` every
  `slot_keep_fresh_hours`. A lane's first push then sends only what the lane added, not
  every evidence frame committed since the slot's last lane. Events `slot_kept_fresh` and
  `slot_keep_failed` (a failed push is tried again at the next check).
- **Disk.** Each slot's disk is read every ten minutes; at `slot_disk_alert_pct` one alert a
  day names the slot, the percent and what is free.
- **Version.** Each slot's Foundry version and commit are read with the disk. The status
  board shows disk, version and the last refresh under each slot, and marks a slot that runs
  another version than the coordinator. While a slot does not answer, the last good reading of
  disk, Foundry and image stays, with "does not answer, last read ... min ago" (v0.181.424); every
  decision goes by what its own round read.

**The slot gets the files that are running.** Before a gate run the deployed Foundry is
pushed to the slot's host. When the deploy checkout's files are ahead of its last commit (a
deploy by copy), the push now sends a commit made of the files as they are on disk: every
change to a tracked file, and new files inside the code packages. It is made with a
throwaway index, so the checkout's HEAD, branch, index and files are untouched. New files
outside the code packages (state, notes) are never sent; the gate's push line counts them.

**By hand** (`python -m foundry_coordinator slot-keep <project> <command> [--slot ID]`):

| Command | What it does |
|---|---|
| `status` | each slot's disk and Foundry version, read now |
| `push` | push the main branch to the slot's copy now |
| `save-dirty` | list each checkout's modified and untracked files and copy them to `<state>/slot-saves/<slot>/<time>/` on the workstation; changes nothing on the slot |
| `sparse --yes` | `save-dirty` for the Blender checkouts, then set them to a sparse checkout without `docs/evidence` |
| `repack --yes` | `git gc` on the slot's bare copy |
| `clean --slot ID --yes` | the clean-up below on one idle slot now, step by step on the screen |

**The tools a slot installs.** A slot's checkout installs the tools the game's `rokit.toml` pins
whenever that list differs from what the slot last installed: on its first checkout, and on every
later move to a commit whose list is another one. A tool from a source (owner/repo) the slot has
installed from before, or that the commit it stands on names, installs by itself at any version.
A tool from a new source waits for the owner: the checkout is refused before anything on the slot
changes, the gate fails with the source's name, and the slot stays on its commit. Add the source
to `slot_tool_sources` on the project's settings page and the next gate installs it; from then on
the slot has used that source. The file is read strictly when a commit changes it: it may hold
comments, the `[tools]` heading and lines `name = "owner/repo@version"`; a commit that makes it
anything else, or that changes a tool list in a game that holds another one Rokit reads
(`aftman.toml`, `foreman.toml`), is refused until the commit is put right (no setting lifts
that), so nothing is installed unseen. A tool list that a
commit does not touch is not asked about. A slot's first checkout of a game has nothing to
compare with and installs what its commit pins (a new slot gets that commit from the reseed).
The record of used sources is the slot's own, for whatever game it serves. A slot from before v0.181.388 has no record of
what it installed: its next checkout looks at the tools, and a look that fails while the list
did not move is a note in the gate's output, not a failed gate (the look is tried again at the
next move). A tool list whose file name is not in small letters (`Rokit.toml`) is refused at
every move after the slot's first checkout, also when the commit did not touch it: a disk
that does not tell the cases apart would hand it to Rokit unseen. So is a `rokit.toml` that
holds a NUL byte.

### The clean-up of an idle slot (`slot_clean.py`)

With `slot_cleanup` on, the coordinator cleans up a remote slot (Linux or Windows) by itself:
once a day, and after a sprint on it ended (at most once an hour). Only while no lane is bound
to it, nothing holds it, its host says that nothing runs there, and the project is not paused
(a clean-up asked for by hand runs also while it is paused). The first slot of a project
is cleaned alone; the others follow a day later. One slot at a time.

The steps, in this order. **The first that fails ends it**: the slot stays usable, and the status
board says which step it was and why.

| Step | What it does |
|---|---|
| `look` | reads the branches, checkouts and sizes on the slot |
| `save` | copies every changed or untracked file of every checkout to `<state>/slot-saves/<slot>/<time>/` on this machine and checks the copy by number, size and hash; a file already saved is not sent again |
| `prove` | every commit on the slot is on this machine with all its history; those that the main branch here does not hold go into a backup file first, also the ones of a sprint's branch, which may go one day (`commits.bundle`, read back before it counts; a later file holds the new commits only, and `commits.txt` beside it names the files to read first). Also the ones nothing on the slot leads to any more: a branch that was pushed over, a dropped stash |
| `branches` | removes `slot/<sprint>` of finished sprints and `blender/<worktree>` of worktrees that are gone; never `slot/_keep`, never an open sprint's |
| `evidence` | with `slot_cleanup_evidence` on: every checkout but the lanes' is set to leave finished sprints' folders under `docs/evidence` off the disk (they stay in git; an open sprint's folder and every changed file stay). Off (the default): nothing is left out, and Studio's checkout, when it was thinned before, gets its files back (the Blender ones stay as they are found); when they cannot come back (a full disk) the clean-up goes on with its other steps and the board says so |
| `scratch` | empties `.plan/tmp` and `tmp` **without saving them** (git ignores both), except the open sprints' files, the recent gate results whose passes a later gate may carry, and a git repository made in there |
| `pack` | makes the copy with the shorter history beside the old one and has git check it; nothing of the old one has changed yet |
| `cut` | tells the checkouts where the history ends, then puts the checked copy in place and removes the old one |
| `check` | git's own check of the copy and of every checkout, the changes in each compared with before, one push and one fetch |

- **How far back.** `slot_history_days`, or the first start of the oldest open sprint and the commit
  it started from when that is earlier (a sprint that was reset or opened again counts from its
  first attempt). The commits the checkouts are on always stay, and so does every stash.
- **This machine's copy keeps what it has.** The clean-up only reads it. (It may itself hold the
  recent files only: see "Which machine holds the whole history".)
- **A branch from before the cut** is still accepted: the coordinator sees that the slot lacks
  its older commits and sends them with it. No gate stops for it.
- **Room.** The new copy needs its own size free beside the old one. With less, all other steps
  are done, the history stays and the board says how much is missing.
- **It gives way.** A lane started on the slot, a gate or a Blender job that waits for it gets it
  between two steps, up to the end of `pack` (a job that waits meanwhile may give up and be tried again); the clean-up is tried again half an hour later. After a failure it is tried
  again a day later, with a notice to the Lead. After one that failed while the history was being
  changed, no other slot is cleaned until this one worked; after three of them in a row it holds
  only itself back.
- **When the connection breaks**, or the coordinator restarts, a step may go on on the slot. The slot
  stays locked until none runs there any more, and a half-made copy is removed.
- **A lane store the container does not show** (the slot's lanes were switched off) reads the
  copy's old commits. The history then stays, and the board names the store: switch the lanes on, or
  delete it when nothing in it is needed.
- **Names.** A saved file whose name not every machine allows (`C:/...`, `\`, `?`) has these signs as
  `%XX` in the tar. The `.txt` file beside it has the real names.
- **Limits.** One checkout may send 8 GB, `slot-saves/<slot>` may hold 40 GB, and 2 GB of this
  machine's disk stay free. Beyond that the clean-up stops and says so. Old folders in `slot-saves`
  are never deleted by themselves. When it is full, move the slot's whole folder: its backup files are
  read together. The next clean-up starts a new one.
- **History that is gone.** When a commit's older history is neither on the slot nor in a backup file
  any more (somebody deleted one), what is left is saved, and the status board says so once.
- **Other repositories** in the container's `work` folder are not touched.
- **Another user's slots** are cleaned by that user's own coordinator and saved on their machine.
  Their slot's host needs v0.181.378's scripts once: `setup-host.sh --repair`.

### Which machine holds the whole history (`full_copy.py`)

At least one machine should keep every commit and every old file of the game, as a rule the
workstation that runs the project. The others may take the recent part:

- **A new workstation** clones all commits and today's files. Git fetches an old file when somebody
  opens it. The installer does so only when another workstation that reports to the router now holds
  the whole history; `--full-copy` (Windows: `-FullCopy`; in the setup wizard a tick) asks for all of
  it anyway. A clone that is there already is never changed.
- **A new slot** gets the last `slot_history_days` of history with its first push, or more when an
  open sprint started before that, and older commits when a branch needs them.
- **Fleet names the full copy** and warns when no machine that reports now holds one (also a
  workstation on standby counts). To make a workstation the full copy, run in the game's folder there
  `git fetch --refetch --no-filter origin`, and when that has ended `git config --unset
  remote.origin.partialclonefilter`. It counts once git has checked that every file is there, which
  the coordinator does by itself within a day. A clone from a server that cannot leave files out
  is complete but still counts as partial: the same two commands settle it.
- **Once a week** (`full_copy_check_days`) git reads each whole copy again, at the lowest priority and
  without writing, also on a workstation on standby. Only missing and damaged objects are faults;
  how an old commit was written is not. A fault gives one notice and a warning on Fleet; the check is
  made again a day later, and once a week when that finds the same. It ends with the coordinator and
  starts again after the next start. Nothing is repaired by itself. For a large game it reads for a long time: 57 GB from a disk
  that gives 200 MB/s is about five minutes of reading alone, and git's own work comes on top.

### Keeping the slots busy (`slotfill.py`)

With `slot_auto_fill` on, once a minute a slot that has been free for
`slot_auto_fill_minutes` (an enabled `[slots]` entry with no live lane bound to it), with a
seat left under `max_agents` and the project not paused, starts one sprint on a lane named
after it. In queue order, the first of:

| Rule | Which sprint |
|---|---|
| ready | approved, never started, on no lane, every dependency complete. When nothing holds the main checkout, the first such sprint is the workstation's and is left to it. |
| moved | a main-line sprint that already ran sessions and waits READY with its last session ended, while another sprint holds the main checkout (what `tracks start --move-started` did by hand). |
| early | only with `order_deps_early`, and only when neither of the above exists: a sprint whose every unmet dependency is marked order-only in its plan. The dependency is taken off its queue entry (as `queue set-deps` did) and stays off. |

A sprint is never picked when it is workstation-only (`workstation_only_sprints`), when its
plan has no file list, or when its plan shares a file with any other open sprint (the
append-safe ledgers aside), except sprints that wait for it anyway. A refused lane is an
event (`slot_fill_refused`) and the sprint is left alone for half an hour. Every start is an
event (`slot_auto_filled`) that names the rule, and a line in the watch log.

**Marking a dependency.** In a plan, `**Depends on:** FIN-5 (order), FIN-4a (files), BAL-2e`
says FIN-5 is there for scheduling only. `(files)` or no mark is a real dependency: the
sprint builds on that sprint's files and always waits for it.

Both switches ship off. With them off the status board still says, for each free slot, what
would start and by which rule, or why nothing would.

### Model watch and the budget mode (`modelwatch.py`, `budget_mode.py`, router `budget_caps.py`)

**Which model serves a sprint.** Every five minutes each working implementer session is
looked up in the router's ledger (`served_models`). A route that is not the first of the
session's persona raises one alert per session and route: "FIN-5 is being served by
strata/qwen3.8-flash, route 3 of 3 of Foundry-Kilo-Implementer; expected
meridian/claude-sonnet-5-5", followed by what the router says about each route above it. A
persona whose first route is the local model is expected to run there and is never
reported. Switch: `served_model_alert`. A route is known by its model: the first model served under another backend's name (a second connection to the same provider) is the first route, and a lower model under another backend's name is told with its own place on the list.

**Waiting instead of running on the local model.** With `pause_when_paid_models_out` on, a
sprint whose persona starts on a paid model does not start while every paid route of that
persona is out. A route is out when each of its accounts is marked unavailable or has a
usage window at or over the backend's own cutoff (`primary_cutoff_pct` in the router's
admission answer, not the lower cutoff for optional helper work). The sprint waits until the
earliest reset the router reports, uses no attempt, and one notice says until when; another
event (`paid_models_back`) says when it is over. A route the router cannot read is not
"out": nothing is paused on a guess. It ships off, so today's fall-through to the local
model stays until it is switched on.

**The budget mode.** `budget_mode` is one switch over what used to be four places:

| Mode | Coordinator (agent caps) | Router (cutoffs) |
|---|---|---|
| `normal` | `max_agents`, `resources.claude_agents` as set | Router settings as set |
| `save_claude` | at most `save_claude_agents` Claude sprint sessions, counted even when `resources.claude_agents` is 0 | Claude's cutoff at most `save_claude_cutoff_pct` |
| `save_all` | the same, and at most `save_all_agents` sprints at once | the same, and every other backend with a cutoff under Router settings at most `save_all_cutoff_pct` |

Nothing is rewritten in the project's settings: the caps are read through the mode, and the
router works the cutoffs out again from Router settings and the projects' modes each time
either gets a new revision, so `normal` puts every value back. The order of a persona's
routes is not changed: past a cutoff the work goes to the next route, as it does with the
cutoffs under Router settings. The cutoff is router-wide, so chat is held to it too. With
several projects the lowest cutoff asked for counts. A backend with no entry under Router
settings is not touched (the deploy's notes name it). The status board shows a saving mode
and its numbers; the switch to it and back is an event (`budget_mode_changed`) and a line in
the watch log.

### Quality records (`quality.py`)

`[automation] quality_records` (off; on for a new Roblox game). Every five minutes, off the
tick, the coordinator writes down for each ended agent session the model that really served it
(the router's ledger, never the persona's name), its calls, and its tokens: input, output,
thinking, read from and written to the cache. For each finding of a code review it writes down
what became of it once the next review of that role is in:

| Outcome | Meaning |
|---|---|
| fixed | code or tests changed, and the next review did not ask again |
| again | the next review asked for it again |
| paper | only documents, logs or pictures changed, and the next review did not ask again |
| dropped | nothing changed, and the next review did not ask again |
| unchecked | the sprint ended without another review |

A session the router does not know is asked about six times, then stays "not known". It starts
with the last 30 days. Nothing decides on these records.

Automation -> Quality shows each measure for the newest 25 finished sprints beside the 25 before
them, with how many cases it counts, and which models served each role. The numbers are counted
again every ten minutes.

### Smaller sprints (`sizing.py`)

`[automation] split_sprints_above` (0 = off; 1000 for a new Roblox game). Sprints that changed over
1,000 source lines needed 57 sessions, the others 9. With a limit set, a model reads the plan of a
sprint once, before its first session, and estimates the source lines it will add or change. Above the
limit it also names the first parts.

- Each part becomes a sprint of its own: `<ID>-P1`, `<ID>-P2`, ... with a plan, a review and a gate. The
  coordinator commits the plans and queues the parts before the sprint, on the sprint's track.
- The sprint itself keeps its whole plan and runs last. It builds what is left and proves every
  acceptance line. So a split cannot lose or add scope, and what waits for the sprint waits as before.
- A part changes only files the sprint's plan lists, and its own check file. An answer that breaks this,
  or leaves a part above the limit, goes back with the reasons, twice at most.
- Without a usable answer the sprint starts in one piece, with an event that says why. So does one that
  cannot be cut sensibly.
- Not sized: tier C sprints (pictures and models), fast lane sprints, a sprint that already ran, a plan
  with the line `Split: no`, and a sprint that `role_overrides` or `workstation_only_sprints` name (its
  parts would run without that).
- The written plans are read back before they are committed: the same tier and risk, the files and the
  order that were meant, and the sprint's own plan unchanged in all of that. Else it starts in one piece.
  A plan that changed since the answer is asked about again.
- After a split the sprint waits in the queue for its parts. A part that is cancelled or fails stops it,
  as any dependency does. Cancelling the sprint does not cancel its parts; a notice names them.

Events: `sprint_sized`, `sprint_split`, `sprint_not_split`. Automation -> Quality shows the sessions of
big sprints, each with its parts, split and not.

### What a review may send back (`review_rule.py`)

`[automation] review_product_only` (off; on for a new Roblox game). Many rejections named only
plans, logs and evidence, and led to no change of the game. With the setting on the reviewer gives
each finding a kind. Only `product` (wrong, incomplete, unsafe), `scope` (outside the task) and
`test` (a check that proves nothing, or nothing proves the change works) send a sprint back.
`evidence` and `paperwork` go to the closing step as notes: into the prompt of a CLOSE session, or
under the follow-ups of a templated summary. A project whose closing runs no session and writes no
summary has them in the sprint's events only. Ticks, log lines and evidence files are checked by
scripts before the review, as before, and those checks still stop a sprint.

A review that asked only for evidence and paperwork is stored as an approval, with what it asked.
When in doubt it stays a rejection: a finding without a kind, on a source or test file or that names
code or is called major, an answer that could not be read whole, evidence the ledger misses too, and every repair or
missing piece of evidence that is about more than a document it names by its path.

`[automation] blind_review_percent` (0; 5 for a new Roblox game). That share of the approvals is
reviewed once more. The second reviewer gets the sprint's whole diff and no word of the approval or
of earlier reviews. It is `blind_review_persona`, else the project's reviewer, never an author. The
approvals are picked by their own id, so nobody can foresee which. A blocker or major finding goes
back to the sprint as any review does, in place of the approval; smaller ones go to the closing step.
The sprint waits for the answer, and until then nothing of the approval is recorded. A blind review
that cannot be made or cannot judge (no independent reviewer, a diff too large for one packet, a call
that fails, a restart in the middle, an answer BLOCKED) is dropped and never stops a sprint. It does
not count against the sprint's review budget.

With `review_product_only` a file in Git LFS is listed with the size its pointer gives: a reviewer
took the 200 bytes of a pointer for an empty picture.

Events: `review_paper_only`, `blind_review`. Automation -> Quality shows how many rejections led to a
change of code or tests (with both settings off too, as the figure to compare with), and how many
approvals the blind reviewer would have sent back.

### A second look at lowered expectations (`second_look.py`)

`[automation] second_look` (off; on for a new Roblox game). A sprint can turn green by asking for
less. With the setting on, an approving code review does not finish the review while the sprint's own
commits lower what a test expects. The list comes from git, never from what a session says:

- a row of the test index is gone, expects fewer passes, accepts more failures or runs fewer steps
  (`tests/RegressionIndex.lua` of a Roblox game; a named subset counts as a row too);
- a check file is deleted, loses lines that check something, or drops names from its own list;
- a check of another sprint, or test code that several checks share, is changed;
- any test the Lead approved a change of, or changed itself.

One model call judges the list: old beside new, the plan, and the messages of the commits that
touched those files. It goes to `second_look_persona`, else to the project's deep reviewer, else to
its reviewer, and never to a persona that wrote the sprint or to the Lead's. When none is left the
sprint stops and says so. What it does not accept goes back to the sprint as findings: the
expectation is put back, or the reason goes into the message of a commit that touches the file, and
the changed list is judged again. The same list with the same reasons is never judged twice. A call
that fails four times stops the sprint; it never counts as a yes.

Event: `second_look`. Automation -> Quality counts the lowered expectations per finished sprint.

A game whose `tests/RegressionIndex.lua` has the line `local declaredLists = true` (every new kit
game) names the PASS lines of each check in the check itself, `M.EXPECTS = { "...", ... }`. The gate
fails a selected row whose `expectPass` is not the length of that list, a list that names a line
twice, and a run that did not print one of the named lines. A game without the line is unchanged.

### The player walk (`walk.py`)

`[automation] player_walk` (off; on for a new Roblox game). A model plays the game at main's HEAD as
a new player: from an empty profile, on a desktop and on a phone-sized screen, one step of a list
after the other, with a mouse and a keyboard and nothing else. It answers from pictures of the screen.
A second reader then gets the step, the inputs and the pictures, but not the player's opinion. A
step works only when both say so. When one says it works and the other that it does not, it counts as
not working, and the owner decides on the page; how often that happens, and how the owner decided, is
counted there.

A fault of the harness is no fault of the game: when an input was not made, the second reader cannot
tell from the pictures, or the walk ended before the other screen of a step for both, the step is "not
walked". It neither fails nor counts as
repaired, and it still holds a milestone.

**When.** After `player_walk_every` finished sprints, before a sprint of `player_walk_milestones`, and
when the owner presses "Walk now". A milestone sprint starts only after a walk that began after its
turn came and left no Critical or High step broken or not walked, or after the owner let it start
with a reason (Automation -> Player walk). A walk takes Studio and the main
checkout as a merge gate does: main sprints and merges wait, tracks go on. A new main sprint waits for
a due walk, for two hours a day of a free main line at most; then the line goes on and the owner is
told. It ends after `player_walk_minutes`; steps left over, a phone pass that never began included,
count as not walked. One that cannot run is tried again after 30 minutes, then less often; after
three failures in a row, or six hours in which it could not even be tried, the owner is told why.

**Who sees the list.** The admin and the project's owner, on Automation -> Player walk. The router
keeps it, for the owner signed in as a person or an admin: a workstation's key does not read it. The
coordinator gets it only for the walk that runs, into memory, and each time is in the router's event
log; its store, log, events and notices
hold numbers only, and there is no agent session and so no transcript on the machine. Building
sessions, reviewers and the Lead never get it: a session that is to repair a step gets that step's
finding, from the owner. The walk's own model calls hold the list, so the router keeps them in its
training archive only: no recall, prompt, training set, records route, request log or export gives
them back (`client_auth.PRIVATE_WORK`). A program that runs as the coordinator's own system user could
take the coordinator's key and read the list; nothing hides it from that.

**Where the steps come from.** Five that hold for any game (a new list starts with them), what the
owner writes, and what the plans of the sprints finished since the last walk promise a player, written
by the second reader's persona, never by a session that built it. A step from a plan is Medium at
most, so it holds no milestone until the owner raises it. Other defects the player notices are
proposals: they count only once the owner takes them.

**What only the owner does.** To remove, reword, lower or switch off a step that is on, and to let a
milestone start with steps open. Each needs a reason, and the page keeps who, when and why. The
coordinator and the Lead have no route for it. No sprint is started for a step by itself: the owner
gives a finding to a sprint and names it at the step. A step that still does not work at two walks
after that sprint had finished is named in the notice, for the owner to decide how it goes on.

There is no agent session of a walk, so there is no transcript to delete (D74).

**The empty profile.** `player_walk_reset` names a Luau file of the game that empties the test
player's saved entries under their Studio names and answers `PROFILE EMPTY`. Without it no walk runs.
After it ran, Studio's sources are compared with the commit again, before the play session.
A new game has `tests/walk/ResetProfile.lua`.

Settings: `player_walk_persona` and `player_walk_reader` (empty: two of the project's personas that see
pictures). Events: `player_walk_started`, `player_walk`, `player_walk_failed`. Automation -> Quality
shows how many steps that did not work in one walk work in the next. The runner's half is
`studio_gate walk` (`projects/roblox/studio_walk.py`), on a Linux slot too. A Windows slot's relay
passes no mouse or keyboard input, so there is no walk there.

### Checks first (`checks_first.py`)

`[automation] checks_first`: `off` (the default, also for a new Roblox game), `trial` or `on`.
The plan is docs/plans/CHECKS_FIRST_PLAN.md; this is its part 2 (the step), its part 3 (the
lock) and its part 4 (what "done" asks for, below). The measurement of its part 1 has not been run, so nothing says yet whether the
step pays for its wait.

Who takes part: a sprint of tier A or B (every tier but C) whose plan has acceptance lines and of
which nothing has started. Not: tier C, fast-lane sprints, sprints with a picture approval (their
pictures have their own list), and a sprint whose plan has the line `Checks first: no` (a reason
may follow on the line). `trial` takes every second sprint that could take part, in the order they reach the
step, and records the group of each.

What happens, for a sprint that takes part:

1. Its first session is a **checks session** (the implementer's persona). Its edit tools reach
   the sprint's check files and nothing else: in a Roblox game the sprint's
   `tests/checks/<ID>_check.lua`, the Lune specs and negative controls its plan lists by name, and
   `tests/RegressionIndex.lua`; in another project the files of `checks_first_files`. The list is
   taken once, when the step starts; a line added to the plan's file list later adds nothing to
   it. The session writes one check for each acceptance line and names the line's label in it
   (`C1`; a line without a label of its own is `L<n>`, by its place), adds a negative control, and
   stops. (A session also has a shell, which the rules do not cover: the next step looks at what
   it left.)
2. **The coordinator looks, without a model.** The session committed; it changed only check
   files and left nothing else changed; every acceptance line is named in what it wrote (the lines
   it added, not what stood in a file before); a negative control is there; and where the project
   can run its new checks, they fail now. In a Roblox game those are the new Lune specs, run on
   the workstation: each new spec must have at least one failing test (a test of something that
   must stay as it is may pass). In another project it is `checks_first_command`. A run that
   cannot be made (no `lune`, a checkout on a slot) is recorded as not run and blames nobody.
   What is wrong goes back into the same session, at most twice.
3. **One read.** The reviewer's persona (`checks_first_persona`, else the project's reviewer,
   never the writer) reads the plan and its acceptance lines beside what the checks session
   wrote and says what is missing or backwards. Its remarks go back into the checks session once; nobody reads a second
   time. If the reader does not answer in 30 minutes or three tries, the checks stand as they
   are and the record says so.
4. **The record** (`tasks.data.checks_first`): the commit, a hash of each check file and of the
   acceptance lines, and what the test index expects of the sprint's check. Event
   `checks_agreed`.

Then the building session starts with today's first prompt and a short section that names the
check files. The step is built never to stop a sprint: when the checks cannot be put right in two
rounds, the checks session stops blocked, or it ends in any other way before the checks are agreed
(an error, or a lost session after its one second try), the sprint builds as today and its
record says why (`checks_not_agreed`).

Cost: one more session and one model call for each sprint that takes part. The checks session
and the first building session are one implementation attempt (a checks session that fails as any
session can costs what a failed session costs); the checks session counts as one of the sprint's
sessions (`max_sessions_per_task`). While the reader is asked, the sprint keeps its checkout, for
30 minutes at most.

A checks session that ended before the checks were read, for a reason that costs the sprint no
attempt (a lost session, a model that is busy), is started once more; if that one ends the same way, the sprint builds as
today. A note the owner queued for the sprint is delivered into the next session that starts,
which can be a checks session; the building session after it is told it again, once, under its
own heading, whether or not the checks were agreed (a note written for one session only stays
that session's). Known in
this version: a Roblox sprint whose checks session adds no Lune spec has nothing to run before
the build, and its record says "not run".

**The lock (`checks_lock.py`).** From the record on, a building session is held to the agreed
checks in three places:

1. **Its rules.** The edit tools are denied the agreed check files (after the scope's own
   rules; the last rule that matches wins). The test index is left editable: the build adds its
   own rows there. A session adds its own checks in new files. The rules stop the edit tools,
   not a shell command.
2. **When a session's work is verified**, as one row of the coordinator's own checks
   (`coordinator.checks_lock`): each agreed file at the session's commit against the agreed
   text. Adding is allowed: new lines, new functions, new files. A line of an agreed check
   that is gone, changed or moved is a finding, and so is a removed file. Of the test index
   only the sprint's own row is held: it must still be there, expect no fewer passes, name no
   fewer steps and allow no more designed failures. The finding sends the sprint back like any
   failed check, names the commit each file was agreed at, and says how to put the text back.
3. **The second look** (`second_look`, when it is on): an agreed check file no longer counts
   as "a check the sprint made itself". What a commit of the sprint lowered in it after it was
   agreed is looked at; what the checks session did while it wrote the checks is not.

**When an agreed check is wrong**, the building session does not work around it. It commits
what it has and ends its turn with a block in its report:

    ```CHECK_CHANGE_REQUEST
    {"file": "tests/...", "check": "which one", "wrong": "what is wrong", "should": "what it should say"}
    ```

One model call decides, by a persona that wrote nothing for this sprint and is not the Lead's
(`checks_first_persona`, else the reviewer, else the deep reviewer; never a persona one of the
sprint's checks or building sessions ran under, a helper's, or the Lead's `[lead_manager] persona`). It sees the
plan's acceptance lines, the file as agreed and the request.

A request is put to somebody only while every agreed check file is exactly as agreed and
committed (of the test index: while the sprint's own row is as agreed). A session that has
touched one of them, even by adding a line, is told to put it back and ask again; after two
such tellings its report is handled like any report. This is because a yes takes the file as
it then is: nothing of the session's own may be in it.

- **Yes:** the building session ends. A checks session makes the change; its edit tools reach
  that one file only. The record takes that file again as it then is, and a new building
  session goes on, told what became of the request. A change left uncommitted is asked for
  once; if it is still not committed, the agreed text is put back and the check stands. A
  change session that was lost: what it had committed to the file is taken, the rest is
  dropped. A change that was agreed and not made may be asked for again.
- **No:** the reason goes back into the same session, which builds on.
- No answer in 30 minutes or three tries, nobody to ask, or a plan whose acceptance lines are
  no longer the ones the checks were agreed against, is a no: the check stands.
- A sprint has two such requests. The third is a decision for the owner (kind
  `expectation_change`: allow, or keep the check). It is answered on the control center's
  page, not from a chat, because its question holds the session's own words. While it waits,
  the sprint keeps its checkout and its session; nothing times it out. The owner chooses one
  of the two; a typed answer that names neither is not taken. After that one, the next request is
  refused without asking anybody, and further ones are not recorded.

Cost: a request is one model call. A yes is also one checks session and one more building
session, both counted in `max_sessions_per_task`; neither costs an implementation attempt.
Events: `check_change_asked`, `check_change_answered`, `check_changed`.

What the lock does not do:

- It compares lines. A line added to an agreed file can still switch a check off (an early
  return, a comment opener, a skip). The second look and the reviewer are what reads that.
- After a yes it takes the whole file as the change session left it. Nobody reads whether that
  session changed only what was asked; it runs on the implementer's persona. The second look,
  when it is on, reads what later commits lower in the file, not the agreed change itself.
- It does not hold a Lead's own write session to the rules (the row still compares its commit),
  and a change another sprint's merge brings to an agreed file is found at the next
  verification of this sprint.
- Switching `checks_first` off does not release a sprint whose checks are agreed already: the
  lock follows the record.
- It reads git and the files in the checkout. A git hook or a filter set up inside the
  checkout by a session with a shell could still change what a commit holds.

**What "done" asks for (`checks_done.py`).** When a session's work is verified, every label of
the recorded acceptance lines is looked up in the agreed files, and the checks that name it must
have passed at that commit. What is asked for comes from the record, not from the plan or the
files as they are now. The setting is read each time, so it also holds for a sprint whose
checks were agreed before it was switched on.

- `on`: one more required row, `coordinator.checks_done`. A point whose check failed, printed
  no result, or passed at another commit sends the sprint back, and the finding names the
  point, the file and why. While the plan still has open steps the row is not asked.
- `trial`: the same is recorded and shown on the sprint's page. There is no row, no session and
  no reviewer is told, and nothing waits. `checks_first_command` is not run for it, because
  that would take the sprint's time: those points say "not run".
- `off`: nothing is read, written or said.

Where a result comes from: in a Roblox game the log of the Lune run made for this commit (a negative
control must have failed there; where the sprint's tier runs no Lune, the run is made for its agreed
specs), and for the sprint's Studio check its own `PASS:` lines in the last gate that is bound to this
commit. Any other file: `checks_first_command`, which must end with exit code 0 now. An adapter for
another kind of project can answer itself (`checks_outcomes(spec, head, want, results, track, run_as)`).

**A pass that was carried over** counts exactly as the gate counts it: both ask one function
(`studio_gate.past_use`). It looks at the code in `src/` and `tests/` that the check uses, at what runs it
(the runner, the test library, the index), at the packages and at `default.project.json`; at no other
file. It says no more than the run it comes from printed: that run's own lines are read from the evidence
log, now or as it was committed before, and a point without a line there, or a run whose lines are not at
hand, goes to the reviewer. The page names the commit where the check really ran. What
`checks_first_command` covers nobody can tell, so it runs at every commit.
It runs in the checkout: a file it leaves or changes there that git does not ignore counts as the sprint's
uncommitted work. The sprint's page names it. With `on` the sprint stops before its build and waits for you;
where only such files make the checkout unclean later, it stops again instead of starting a session, and a
`trial` stops there too. Only a file that is exactly as the command left it counts as the command's, also when it lay
there uncommitted before the sprint; one that a session or you edited since is checked as without the command. Let git
ignore them (a line in `.gitignore` or in `.git/info/exclude`), or have the command write elsewhere, then press
Unblock. Foundry deletes none of them. What you change during such a stop outside the sprint's own files, committed or
not, counts as yours: no session is sent for it, and a session that changes it later is sent back. (A merge you make then
counts as before. A Python command leaves no `__pycache__`.)

**A green file that shows nothing for a point** (no printed line names the label, or only a comment
does) is no pass for it. The reviewer gets that point to judge, with the reason. The same for a FAIL
line of a check that has failures by design. So a check should print its label also when it passes;
the checks session is told so.

The reviewer is told which checks were agreed, how each came out, which points have none, with
the question whether the problem is really solved. It sees the lines that were added to an agreed file
since (the agreed lines still stand, but an added one can switch them off), and it is told when a file
that runs the checks changed: what the command names, the files named in those, a test runner's usual
settings, and in a Roblox game the runner, the test library and the project file. Those files are not
locked. With the rule on no review starts beside the checks. Before the approval, in the closeout and
after a wait for a person, for a push or for the training record, the outcome must still be there for
the reviewed commit: a repair after the review brings the sprint back to its checks.

A check that **cannot be run** (no `lune`, a manual suite, no command, a checkout on a slot where the
command is not run, no end in 15 minutes) is never a pass, and no session can settle it. The owner
gets one question (kind `expectation_change`), answered on the page only: no phone button, chat, model
or timeout answers it. The alert itself may go to the phone.

- `review`: the code review judges these points at this commit, also where the project asks for no
  review, and also at a track's merge. An approval from before the answer does not stand for it.
- `wait`: the sprint stands still. No new session, no second question and no Lead case, until the
  owner presses Unblock on it, the sprint itself has a new commit, or the cause is gone (the rule is
  switched off, a command is set). It then goes back to its checks, not to another building session.

A new commit is the sprint's own when its message begins with the sprint's id, as the sessions write
it. Other work in the same checkout does not end a wait and does not use up an answer. A commit without
the id cannot be told apart from other work: press Unblock after it.

An answer holds for the sprint's work it was given about, those checks and those reasons; anything else
is asked again. At a merge it holds for that very commit. A project that cannot run such checks at all
(no `checks_first_command`) is asked once for all its sprints, now and later. That answer ends when a
command is set; if the command is taken out again, the question comes again. A failed check always
counts. Without the lifecycle part of the coordinator there are no such questions: the sprint is blocked,
and its text says that the owner decides.

A sprint on a track without Studio leaves its Studio checks to the merge. They are written down
as owed, and before the track's merge is finished they are looked up in the merge's Studio run.
Missing or failed: the sprint is repaired as after a red Studio batch. Cannot be run: the merge
waits for the owner's answer and the track stays as it is. After `review` a reviewer judges those
points in the merged work before the merge is finished, in parts when the sprint is too big for one
packet. Three tries, and six hours at most: then the merge ends as failed and says why (an answer that
could not be read, a used-up budget, a usage stop). What another try cannot change is said at once.

A sprint that is opened again keeps the agreement, and its checks are asked for anew (with the
setting off it starts without one, as before). Of a finished sprint, a check file that later
work changed is taken as it is now (`checks_taken_again`). A cancelled sprint whose plan now
has other acceptance lines agrees its checks anew.

The rule looks at a sprint up to its close: an approval that comes after the close, and a track sprint
that was finished while the setting was off, go as before. On `trial` two things differ from `off`: the checks session's prompt asks for
the printed label, and a sprint that is opened again keeps its agreement and the lock on its check files.

Event: `checks_done`, when the outcome differs from the last one. The Quality tab counts the sprints
whose agreed checks had no pass yet when they were handed in. That is an observation: the
sprints are not picked at random, and a check can be wrong too. A comparison is made on the
fixed test tasks ("Checks first" there).

The sprint's page (control center, section "Checks agreed before the build") shows what was
recorded: the files, the commit, who read them and their remarks, each request to change a check
with its answer, how the checks came out, or why the sprint has none.

### A picture review that ends (`pictures.py`)

`[automation] picture_review_ends` (off; on for a new Roblox game). It acts where a model judges the
pictures (`[approval] visual_model`), in the normal flow and in the fast lane, and takes the place of
`visual_rounds_max`, `visual_full_list_after_rounds` and `max_vision_rounds`.

1. **The list first.** Before the first session of a sprint with a picture approval, the reviewer
   writes from the plan what the pictures must show (14 points at most). A 3D sprint uses the asset
   judge's own checklist, written from the reference images. The building session gets the list with
   its first prompt. A reviewer that does not answer holds the sprint for half an hour at most.
2. **The first of a family.** A sprint of two or more models makes one, commits its captures and ends
   its turn with status `FIRST_LOOK`. One call looks at it. The answer goes into the same session, and
   what it found joins the list for the others.
3. **Round 1 fixes the list.** Every frame is looked at before one list goes back.
4. **Later looks check the list and new breakage.** The reviewer sees the earlier picture beside the
   new one. A finding that is neither on the list nor new breakage is kept as a note and sends nothing
   back.
5. **After two fix rounds it ends.** The frames that are still wrong go to Automation -> Pictures, each
   with the reviewer's words, and the owner is told once. The sprint closes and what waits for it goes
   on. "Yes" keeps a picture. "No", with a note, opens the sprint again for exactly those pictures,
   once all of the sprint's pictures are answered and main has its work. The project's owner or an
   admin answers; no key and no chat can.

A frame nobody could judge, after the retry and any waits, is never taken as good: it goes to the
owner too. So does a finding the judge leaves to the owner while others are fixed. More than 40
pictures of one sprint become 40 questions and one that names the rest. A "no" holds until the picture
is another one, also when the setting is switched off meanwhile; a "no" to a question about no single
picture sends every picture to the review again. A question is withdrawn when the sprint was opened
again for another reason and has another picture there now.

If the router does not take the pictures, the sprint waits and sends them again each minute, ten times
at most. After that, or when the router refuses them (its list is full, or it is an older one), the
sprint closes, what was found stays with it as notes, and the owner gets a notice that names them.
Events: `picture_list_agreed`, `picture_first_look`, `pictures_to_owner`, `pictures_answered`,
`pictures_withdrawn`, `pictures_not_sent`. Automation -> Quality counts the fix rounds per sprint, with
the setting on or off.

### Limits that watch progress (`progress_limits.py`)

`[automation] progress_limits` (off; on for a new Roblox game). It needs `[lifecycle] obligations`.
Off, a sprint stops when its sessions, attempts, review calls or minutes are used.

1. **A sprint goes on while it makes progress.** Progress is a new commit with work in the plan's
   files (read from git; documents, pictures and the coordinator's own commits are none), a plan step,
   a Studio gate row that was red and passes for the first time, or a review finding the next review no
   longer asks for. A row counts only when the run played it. Each time a counter runs out and there was progress since the last time,
   all counters start again, and the minutes are extended. This replaces `budget_renewals_per_day` and
   the daily limit on extra minutes.
2. **It stops when nothing moved.** The self-repair and the Lead get that stop first, as they get every
   other. Where neither takes it, or they gave up and would have parked the sprint in silence, the owner
   gets one question (`sprint_limit`): go on, or stop the sprint. It says what moved and what is open.
3. **It stops at `progress_ceiling_sessions` building sessions** (60; 0 = no ceiling) and asks the owner
   at once. A session the fast lane continues counts each time. A session the coordinator saw die with
   the tools does not count, up to as many as the ceiling.
4. **Only the owner answers.** There is no timeout, and no Lead, policy, chat, assistant plan or command
   line can answer. The Inbox does, with "go on" or "stop" (words beside it go to the next session; an
   answer that says neither is refused), or Unblock on the sprint in the control center, which means "go
   on", also after the owner's own "stop". A chat, an assistant plan, a standing order, or a new release
   of Foundry does not move, cancel or reopen the sprint meanwhile. "Go on" gives a fresh budget; at the ceiling, that many
   sessions again. The queue goes on meanwhile.
5. **The same gate row red twice changes the approach.** The session gets the rows, in how many gates
   they were red without a pass between, and the commits that did not help. It must prove the cause
   before it changes code again. In the fast lane, the red gates are counted from the last one in which a
   red row passed for the first time.

Events: `sprint_limit`, `limit_gate`, `budget_renewed`, `time_extended`. Automation -> Quality shows the hours a
finished sprint stood still, by cause, with the setting on or off.

### Faults of the harness (`gate_faults.py`)

`[automation] gate_faults` (off; on for a new Roblox game). It acts on the scripted Studio gate
(`[studio_calls]`): a session's request, the automatic run during verification and a merge batch.
`foundry studio-calls run` runs once, as before.

1. **Studio was not in sync.** When the gate stopped because Studio's scripts were not the sprint's
   (Rojo, the plugin, the place), auto-heal's repair runs and the gate starts again, twice at most:
   after 90 seconds, once Studio's reopening has ended. Then the sprint stops as before. With
   `studio_sync = manual` only its session can copy the scripts again, so it stops at once.
2. **One unchanged rerun.** A gate with 1 to 8 red rows runs the red ones once more before a session,
   a repair or a merge hears of them. The second result counts when it played each of those rows
   itself. A red host half, more red rows, or another red check beside them (boot, the file check) is
   not run again. When the second run cannot start, breaks off or gets no Studio for 30 minutes, the
   first result counts.
3. **A row that flips gets a label and an owner.** A row that was red and passes at the same code
   belongs to the sprint its check is named after, else to the last sprint whose own commit changed
   its file. The session is told: its own check is made steady, another sprint's is left alone. In the
   automatic run during verification, a sprint whose own check flips goes back for it, once per check.
   A merge batch notes the rows in its result. Automation -> Quality lists a row until it passed 10
   runs in a row (3 after its check was changed); a red run starts the count again.
4. **Not covered:** the gates of the fast lane. A run by hand is not run a second time.

Events: `studio_calls_sync_retry`, `studio_calls_again`, `studio_calls_again_failed`,
`gate_row_flipped`, `gate_row_steady`, `gate_rows_changed_code` (red, then green at other code). The measure is the share of red gate streaks that ended with
no change of the game; it is counted with `quality_records` too.

**A Studio slot is given back after a run.** When a run that a session asked for is over (a
gate, or bot matches) and it ran on a Studio slot, the coordinator gives the slot's lock back
at once, not at the session's end (event `slot_released_after_run`). The session's next run
takes the slot again and waits if another lane has it. A run that took frames keeps the slot:
its session may still fetch files from it; so does a second run of red rows. A run that
stopped because of the sprint's own files gives the slot back too. Runs without a session (the
command line, a track's merge batch, the automatic run during verification) end as they
always did. This has no switch. What it changes for a session: after its run the slot may be
at another lane's commit, so the result it gets tells it not to take in-Studio steps on the
slot by hand and to ask for the gate again, which takes the slot and puts it at its HEAD.

**A run that ends during a pause.** A paused project starts nothing and prompts no one. A
Studio run that a session asked for and that was under way is still read: its lines are
committed, its slot is given back as above, and its result waits in the sprint's data
until the project goes on; the session then gets it once (event
`studio_calls_result_waits`). A result that waited for a session that is no longer the
sprint's is dropped; one that cannot be sent is tried again at every look (one warning) and
dropped with a warning after a week. A run that ends in an error of the tooling during a pause stops its
sprint as at any other time (the sprint is blocked and gives up its locks); no result waits.

### The replay set (`replayset.py`)

`[automation] replay_set` (off; on for a new Roblox game). Changing a persona, its prompt or its model
order used to be judged by how the next sprints went. The replay set asks past work again instead.

1. **Cases.** "Collect cases" on Automation -> Quality takes finished sprints whose review found a real
   fault that was then changed, and some that were clean. The packet for the reviewer is built again
   for that commit, without the project's memory. Two thirds have a known fault. A case can be left out.
2. **Compare.** Two personas, or the same one with the long and the short rules, answer every case
   `replay_runs` times. "Who reviews": is the known fault found (its file, and its place or its
   words), is the clean one approved? "Who builds": the answer is judged by the project's reviewer, who is not told which side wrote it.
3. **The result** says better, worse or "no difference shown". It counts the difference per case and
   shows the margin a difference must pass, so that luck is not taken for a result.
   The cases are what the reviewer of that time found or passed. A new reviewer that finds a real
   fault in a "clean" case counts as wrong there, so look at such a case before you decide.

Nothing starts by itself and nothing is changed by it. "Who reviews" costs cases x times x 2 model
calls, "who builds" twice as many (each answer is built, then judged), two at a time. It waits when a
budget is used up, when the project is paused or while the router does not answer, and a finished build
is kept meanwhile. It stops when one side fails six times in a row, or when the switch goes off. Sprints
whose files are too big for one answer are left out of "who builds". Only an admin starts or stops one.

**Checks agreed before the build** (v0.181.381, the third thing to compare; docs/plans/CHECKS_FIRST_PLAN.md,
part 1). It asks of the game's own past: would it have helped to agree on the checks before the code was
written? One side builds each case as "who builds" does. For the other:

1. the builder gets the sprint's plan and nothing else, and writes the checks the finished work must pass (at
   most 30). The plan is the sprint's plan file as it was before its first commit, whole (up to 60,000
   characters): no tick and no note of the work that followed. A project without plan files, or a plan that
   came with the sprint itself, gives the short spec the build gets; a case whose stored start is
   not a commit before its work (a track that was rebased and opened again) is left out, in `build` too,
   because at that start stand the finished files. The row says how many lists came from
   which;
2. the project's reviewer reads them against the same text and adds what is missing, once (at most 10);
3. for a case with a known fault a judge persona gets the list and the faults the review found later (up to
   five), and says whether a check on that list, run as written, would have failed on one. The judge is the
   project's deep reviewer, or its reviewer; the form can name another persona. It is never the builder.
   A project without a deep reviewer has its reviewer judge lists it read itself, and the row says so;
4. the build gets the agreed list in its prompt. The reviewer that judges the two builds is not told of it.

The row of the run shows the two build sides with their difference and its margin, how many checks a list has
and how many of them the reader added, and the tokens: of one build with and without the checks, of all lists
and of the judge.

The judge is a model, so its share is not taken on trust, and it is not shown at first. When the comparison
has ended, "Label the judge's answers" under the table shows the lists it judged (up to 24, four at a time, in
an order that says nothing of its answer), each with the checks and the faults exactly as the judge got them.
You answer the same question. Your answer cannot be changed, because the judge's answer shows with it. After 8
answers (or all, when fewer lists were judged) the row says the share of fault cases whose list names the fault,
give or take twice its standard error, and how many of your answers the judge agreed with. Before that the
coordinator sends that share to nobody.

What is paid for is kept. A call that fails is asked again alone: the builder's list stays when the reader
fails, the agreed list and the judge's answer stay when the build fails, and the build stays when its review
fails. A list, a reader's or a judge's answer that cannot be read is asked once more at once. A judge that
fails or cannot be read leaves the list without an answer (the row counts them) and takes no build with it; a
judge at a usage limit is waited for. Six lists in a row without an answer of the judge stop the comparison:
the builds are not paid to the end for a judge that never answers. A stop keeps the lists that are agreed and
asks nothing more. The block for your labels stands under every ended comparison on the page that still
has lists to label, and under the three newest whose lists are all labelled.

Both builds read the plan as a sprint is told today (with its acceptance lines, also where the heading has a
note), so a case from before v0.181.380 is not built with less than a new sprint would get. "Who builds"
reads it that way too from this version on: for a sprint that started before v0.181.380 its result is not
comparable with one of an earlier version. It costs, for each case and time, two calls for the side as
today, four for the side with the checks, and one more for a case with a known fault. The builder and the
reader are never the same persona.

### Short rules (`docs/rules/short/`)

`[automation] short_rules` (off). A game made from kit 1.7.0 or newer has a short version of its two
longest rule files. With the switch on, the sessions are told to read those. The long files stay, and
stay the reference. Compare both with the replay set before you turn it on: fewer words are only
better when the faults do not rise.

### What became of each session (`session_grades.py`)

A finished sprint was approved as a whole. When it is COMPLETE the coordinator works out what
became of each implementer session in it, and sends that to the router (docs/TRAINING_DATA.md).
No model is asked, git is only read, and nothing is written in the game's repository.

| Grade | Meaning |
|---|---|
| `accepted` | its commits are in the approved work and on the main branch; `at_once` is false where the same session was sent back first |
| `repaired` | a check, the gate, the review, the picture review, the owner, the closing step or the checks after its merge sent it back, and it was put right later (`repaired_by` names the session; empty when the Lead or a person did it) |
| `dropped` | it made commits and none is in the approved work, they were taken back before the approval, or its track was given up |
| `no_commit` | it made none of its own |
| `not_known` | it cannot be told; the row says why |

- **A session's commits** are those between the head at its start and at its end, along its own
  line: of what a merge brought in only what names the sprint and was made in that time. The coordinator's own commits are taken out (by
  its record of each, and after a rebase by that record's words and moment), and so is what landed
  from tracks and repo changes. A commit whose subject names another sprint is that sprint's when
  a session of it ran at the time. When none did, or a commit on the main checkout names no
  sprint, the session is `not_known`. A commit in the ranges of several sessions (one whose record
  stayed open, or a rebase) is of the one that started last before it was made.
- **On the main branch** a commit is found as itself, by the coordinator's own list of reworded
  commits, by its author time and subject, or by its patch. Author time and subject alone are not
  enough when the content differs. Squashed work, work put on main by hand (looked for in
  everything main got since the sprint began) and a commit that git no longer has are `not_known`,
  never `dropped`; so is a change too small to recognise.
- **Sent back** counts only for what the work itself did. A broken Studio, a time-out, a check
  that passed on the same work later and a planned next part do not count. It is said of the last
  session that made commits, not of one that only closed or read.
- A sprint on a track that is still on its way is graded from its branch. When the track lands or
  is given up, its rows are corrected and sent again. One that was given up is looked at again
  once a day for two months.
- The rows stay in the coordinator's own database and are sent until the router has them.

**The sprints from before:** `python -m foundry_coordinator grade-work <project>` counts them and
writes nothing: the database is opened read-only, so it can run from any checkout. `--sprint ID`
looks at one, `--rows FILE` writes every row down, `--calls-from DIR` counts the sessions whose
model calls are not in a prepared training store. With `--write` it keeps the grades, one sprint at a
time; it waits while a merge runs, and up to two minutes for each run of checks. Stopped in the middle, the next run goes on with the
rest; `--again` does all of them anew. The same two are buttons on the router's page: Logs,
Training, *Finished work*.

**A sprint's own files.** The closing summary lists the files of the sprint's own commits, code
first, then tests, then documents, with "and N more" when the list is cut. For a sprint that
finished earlier the corrected list is on its page in the control center (Evidence); the summary
in the game's repository stays as it was written.

### Worked examples (`work_cards.py`)

`[automation] work_examples`: `off` (the default), `record` or `on`.

A session that starts a sprint often does not know that the same file was changed in good work some
days before. With this on, the first prompt of a building or repairing session holds one card with a
finished sprint of the same project: its title and goal, the files that were changed together, a
piece of its code as it was approved (at most 25 whole lines), the test that proved it, what the review
sent back about code, and the commit to read. For assets: the settings they were made with, as far
as they are written down, and the picture review's words. At most 2,000 characters. It says that it is a
precedent and not an instruction. No model writes it, and secrets are taken out.

**Where the cards come from.** From the sessions graded `accepted` or `repaired` (see above), so
grade the finished sprints first; without grades there is no card, and the page says so. The
coordinator makes them by itself, 20 sprints a minute at most, and only reads git.

**How one is chosen.** Of the sprints that were finished before, are in the code this session starts from
and are not taken out on the page:

1. The files the sprint's plan names decide. A file that few sprints changed counts much, and one
   that more than five sprints and more than one in eight changed (an index, a list of texts) nothing.
   A sprint that shares only a test comes after those that share code. The same kind of work and the
   same words in title and goal add a little. Of equals the newer one is taken.
2. The code shown is of that shared file: the lines a correction left there when a review had sent
   it back, else the piece of the sprint's own that shows most: a function before plain statements, and
   those before a list of data (a sprint with nothing but such a list comes last). A few lines are
   shown with the block they stand in, no piece ends in an open block, and one with fewer than three
   lines of code is none. Of a correction it is the change next to the line the finding names (of a finding without a line, the
   only change of that file); only then what was there before is shown below it, headed "sent back:",
   when it is 8 lines or fewer. Lines with a
   secret in them and files of more than 5,000 lines are passed over.
3. At least half of the lines shown must still be in the code the session starts from. Otherwise the next
   file, or the next sprint, is tried. When some lines are different by now the card says so.
4. Assets that share no code file: a sprint that made assets in the same folder.
5. Nothing near: no card.

What a review said is quoted only when it is about a code file that the sprint changed afterwards,
in whole sentences, and not when a later review said it again or approved the same commit. A minor point
is quoted only for the file shown. Findings on the game's code come before those on its tests, and each names
the commit that put it right where that can be told: the one with that change, or the only one that
changed the file afterwards when the finding names no line. The picture review's words stand only beside a screen, a part of the map
or an asset.

The files changed together are its other code files, the most changed first, without those that every
sprint changes. The test is named with up to two of its rows that speak of the sprint's own matter.
When the text gets too long, second quotes, names and other sprints go first, then code; the goal and the files
changed together go last. A plan whose goal is a list of facts, or a few words without a verb,
gives a card with its title alone.

**One card for a sprint.** Every later session of it gets the same text, or none when the first got none
because nothing was near. A session that starts from code without that work (the sprint moved to another lane) gets
none. A choice may take eight seconds; one that takes longer or fails gives none for that session, and the
next session asks again. The text is stored with the run, so a first prompt that is made again is the same to the byte, also after an update or a change of the
setting. A closing session gets one line instead: the newest accepted summary of the same kind of
work, when that file is in its checkout.

**Past work** (the router's own block, docs/PROMPT_CACHE.md) stays out of a session that has a card. All other
sessions keep it as it is set.

**`record`** chooses and writes down, and shows the sessions nothing. Every choice is an event
(`work_example`): the card, the rule that chose it, the reason, what else was near, its size. The
sprint's page in the control center shows the same under *Worked example*, with *Never show this
one* (an admin's button). A session that has the card in its prompt keeps it.

`python -m foundry_coordinator work-cards <project>` counts the cards of the finished sprints that are graded.
`--pairs 20` shows what the 20 newest would have got when they started, by their plan as it was then, `--sprint ID` one of
them, `--out FILE` writes it to a file. Without `--write` the database is opened read-only.

### Notes and search (`memory/choice.py`, `session_search.py`)

**Which notes a session gets.** `[automation] memory_choice`: `files` (the default) or `words_files`.
A session's first prompt holds the sprint's own notes, its track's, the newest decisions and, in the room that is
left, notes that match. `files` counts the files and folders a note shares with the sprint. `words_files` looks at the words
of title, goal and plan too: a word, a file or a sprint's name counts by how rare it is in all notes, a whole path
more than a file's name and that more than its folder, a long note less, one under a heading "Resolved" half. Of equals the
newer one wins, and notes that say much the same take one place. At most three places, a fifth of the
room, go to notes about the files that many sprints change together. The budget is the same. A session keeps
what it was given first: a later prompt adds only new notes of its own sprint and new decisions, and a change of
the setting reaches new sessions only. When a note was written comes from one `git log` over `docs/memory`, read in a
thread at the first use, and again at a start that finds notes without a day; until it is there the later note in a file
counts as the newer. A note that comes while the coordinator runs, also one it writes itself, gets that moment.

**Searching the past.** `[automation] session_search` (off as delivered) gives a session that builds, repairs or closes
a sprint one tool, `foundry-past_find`: at most three hits of 600 characters from the worked examples and the notes, each with its
source, its day, and which of its files changed since in the session's own checkout ("not checked" when git needs more than
three seconds). A file is called "not there now" only when the commit of the note's day held it. Foundry writes the small server into the project's `kilo.jsonc` or `opencode.jsonc`, and the configs of its
tracks on this computer, denies it to every agent there, and allows it in the new session's own rules; the project,
the database and the folder are fixed in that command. It reads the database only, and ends with the agent server. A config that cannot
be read, has another form, or would not read back as the same with only these entries added, is left as it is, and the
Memory tab says why. The file is changed at once; the agent server is reloaded by Foundry Client at the next safe point. Until
the client reports that, the Memory tab says what it waits for and no session may call the search; when the client gives up
(after two hours without a safe point) it is asked again. With both Kilo and OpenCode each counts by itself. A server the client
does not manage is asked for once; its sessions do not get the search, and the Memory tab says so. The Lead, reviewers, planners and helpers are denied it in their own
session too. Lanes on another computer do not have it. Switched off, the config gets its old text back and the server is gone
after the next reload: a session that had the tool and is used again after that pays once for its whole conversation, because
its list of tools has changed. The same answer by hand:
`python -m foundry_coordinator find PROJECT some words --files src/a.lua`.

**Notes to look at.** The Memory tab's "Check the notes" (admins), or `python -m foundry_coordinator memory check PROJECT`,
lists notes that say the same with the same numbers and names, notes of which every file they name was deleted, and on the page the
approved lessons whose range fits the name of no unfinished sprint, each with what could be done. Only names are compared
there; at work the range is looked for in the request's text, so a listed lesson may still be given. It changes nothing.

### Fixed test tasks (`fixed_tasks.py`)

`[automation] fixed_tasks` (off). Does a help, such as a worked example, make a model solve more? A
finished sprint cannot tell, because no sprint is built twice. Fixed test tasks can: small steps of this
game's past that the fast tests decide, done again many times with and without the help. For Roblox games
with Lune tests, and for personas on the local model.

1. **Collect tasks** (Automation -> Quality, for admins). By rule, without a model: steps where a commit
   with failing tests was followed by the commit that makes them pass, then small sprints as a whole (up to
   5 files and 200 lines of code, at most 2 tasks from one sprint). Each is proved in a small copy: at the
   start the deciding tests fail, with the real code they pass, each twice the same.
2. **Compare the model with itself** first: both sides without a help. Only when they come out equal is a
   comparison worth anything. The page says how large a difference that check could show. The tasks that were
   never or always solved are left out afterwards. After a change of the persona, its model, the limits or the
   tasks, or with more tries for each side, it is asked again.
3. **Compare with worked examples.** Each example is the one a session of that day would have got, never one
   from the task's own sprint. At the end the page says "clear gain", "no clear gain" or "clear loss", and
   how large a difference had to be. While it runs it shows no solved figures. A comparison made again under
   the same conditions says so, with what the others said: each can say "gain" by luck alone. In a try the
   example comes without the line that names its commit, because a try cannot read a whole commit; a real
   sprint can, so the real help may be a little larger.
4. **Compare with checks written first**, under the same rules. One side has a turn before its first attempt,
   in the same working time, in which it writes checks of its own as new Lune specs and builds nothing.
   Foundry records them. At each hand-in a check that was changed or does not pass goes back to the session
   while it has attempts left. Whether the task is solved is decided by the task's own tests, for both
   sides. A session that builds in that first turn loses an attempt. What this cannot show: in a try nobody
   else reads the checks, and both sides know the task's own tests. So it says what more checks add, not what
   the whole step is worth in a real sprint.

The page says how many hours 3 and 5 tries for each side take: from the limit of a try at first, and from real
tries as soon as there are ten.

A try is one session in a small copy without history, plans or notes. It may change files there and run the
one test command; everything else is refused. Its work is judged in a fresh copy with Foundry's own test
files. **A sprint always goes first**: a try starts only while nobody needs the local model, and ends at once
when a sprint asks for it. Such a try, and one that a usage stop, a restart or a broken server ended, is made
again and never counts as "not solved". A try that reached outside its folder is void and made again too; after
three the task is set aside. Six void tries in a row over different tasks are the model's own habit: the
comparison ends with the reason, and no task is lost for it. The page shows both numbers for each side, and the
verdict says when they differ. When another computer takes the project over, a try under way ends.

The sprints the tasks come from are no longer shown as worked examples, are not found by the sessions'
search and are left out of training exports, for good. No result switches a setting.

### Testing the testers (`broken_lines.py`, `picture_labels.py`)

A checker that lets everything pass looks like a clean game. Three things keep watch:

1. **Known-bad samples.** `tools/guard/known_bad.py` in a kit game gives every checker a sample it must
   refuse: a key in a commit, a flipped file, broken JSON. The commit hook runs it when a commit
   changes a checker.
2. **`broken_lines`** (0 = off; 3 for a new Roblox game). After a sprint is done, that many of the
   lines it changed are broken one after the other in a scratch copy (`==` for `~=`, `and` for `or`, a
   number one higher), and the Lune specs run on each. The Quality tab shows the share a test noticed,
   the files no fast test reads at all, the lines whose break nobody noticed, and why a sprint could
   not be tried. A run that never ends, or that fails only now and then, is not counted. It runs one sprint
   at a time, only while no check runs, on the coordinator's computer. No sprint waits for it. Rows
   only Studio plays are not covered.
3. **`picture_labels`** (0 = off). Automation -> Pictures shows you past pictures without what the
   picture reviewer said of them; you answer "looks right" or "has a fault". Half are pictures it
   passed, half are pictures it sent back. The Quality tab counts both kinds of mistake, per model.
   What the reviewer said stays in the coordinator until then. 100 labels give a useful number.

### Testing a merge before main moves (`tracks/candidate.py`)

`[automation] merge_test_first` (off; on for a new Roblox game). Off, a finished track moves main
first and is checked afterwards, so a red check is on main already. On:

1. The track is rebased onto main as before. Main does not move yet.
2. While the merge gate or the Studio batch runs, the main checkout (the only one Rojo and Studio
   read) is on the branch `merge-check/<track>`, which holds the merged code. Main sprints, repo
   changes and other merges wait, as they do for a merge gate without this setting.
3. Green: main moves to what was tested, only from the commit it was tested on. Its files do not
   change again.
4. Red: main never had the code. With `merge_red_repair` the red sprints are opened again on the
   track with the failing rows, and the merge is tested again; after three rounds the track fails.
   A sprint whose rows another sprint verifies later is merged as before.

When a check waits (Studio in use, a retry, a question to the owner) the checkout goes back to main
and main sprints go on. When main moved meanwhile, the track is rebased and tested again; Studio runs
that passed stay passed when only `docs/` changed. A commit made in the main checkout while it holds
the merged code (the coordinator's documents, or yours) goes to main and to the track, never lost.
When the merged code changes `default.project.json`, Rojo is restarted for it, and again when the
checkout goes back.

Events: `track_candidate`, `track_candidate_checkout`, `track_candidate_again`,
`track_candidate_red`. Automation -> Quality counts the Studio checks of a merge that were red on
main.

### Tracks of a project that is not a game (`tracks/plain.py`)

A project with a `[software]` table runs sprints side by side when `software.sprints_at_once` is 2 or more
(as delivered 1); [Projects that are not games](OTHER_PROJECTS.md) says how it looks. Its tracks are always
tested before main moves, on a copy of the commit, so nothing is checked out in the main folder for it.
Moving main is written down first (`landing` in the track's record). A landing that stopped half way is made
good by itself: only files that are exactly the track's are put back, never one that was changed since. A merge that
waited for a file in its way has its turn at the next gap between two main sprints once the file is moved, as for a
game below. Texts for such a project say
"project" (`foundry_automation/project_words.py`); a game's are not changed by a byte.

Events: `track_landing_settled`, `track_pushed`, `track_folder_not_removed`, and the ones of every track.

### The step that moves main to a track (`tracks/landing.py`, v0.181.433)

- Before git moves main's files to a track, the track's record says from which commit to which (`landing`). When
  git stops half way (a program holds a file open, the PC goes off), the files of the track are put back at the next
  quiet moment, and those that were not there before go; the landing is tried again a minute later. Files that are
  neither main's nor the track's are not touched: you get one alert that names them.
- After a stop of the coordinator nothing is touched until main has the track, or git's lock file has been gone for
  20 seconds: the git it started may still be at work.
- Until that is done no main sprint, walk or repo change starts and no other merge goes on. A main sprint that only
  waits for this does not hold it up. What cannot be read or put back is named on the track, and after 15 minutes in
  one alert.
- A file that git ignores and the track brings is not written over, also when the merge is tested first, unless it has
  the very same bytes. That merge waits and names it; main sprints go on meanwhile. Once it is moved, the merge has its
  turn at the next gap between two main sprints after it has waited `landing_drain_minutes`.
- With `merge_test_first` on (off as delivered, on for a new Roblox game) the files are compared with the track's
  commit after the main checkout goes to the merged code, before its checks start, and with main's when it goes back.
  When git left one as it was because a program holds it, the checkout gets main's files again, the track says git's
  words and the merge is tried again a minute later. What cannot be put back at once is on record (`landing`), as
  above. A project without the setting has no such step: main and its files move together.
- A merge that git could not make, with no file known to stand in the way, starts again once main has moved on and has
  its turn like one whose file was moved, with `merge_test_first` on or off.
- A main sprint that comes to its checks while a landing is on record waits for it ("waiting for the merge gate of
  track ..."), also one that was paused and is resumed.
- When the main checkout's sprint and one of a track both wait for the local model, the main one goes first.
- A merge that has waited `landing_drain_minutes` goes before the next main session. A main sprint that only has its
  closing session left ends first; the merge goes right after it, before another main sprint starts. A queued repo
  change goes before the closing session too.

Event: `track_landing_settled`.

### Needs and services (`services.py`, Team Lead piece 5)

A sprint may declare `needs` (`studio`, `blender`, `audio`, `images`, `gpu`, `backend`, `none`): a
`## Needs` block in its plan (the AU adapter reads it into the task spec), `needs:x` tags, or
`data["needs"]` set by the track analysis. Nothing is guessed from the old free-text
`**NEEDS (MCP):**` line, and a sprint without needs behaves exactly as before. Before the
implementer session starts (after the infra backoff, before any lock), the engine asks
`services.ready(needs)`; the services the needs map to must be up (a cheap probe stored in the
`services` table, trusted 30 s). A missing one sets the task's note to `waiting for <service>`,
retries with a 30 s .. 10 min backoff, uses no attempt and never fails the task; when a Foundry Client
component runs that service the coordinator leaves a `start_service` client request (at most one
per service every 10 minutes). The task observation carries `needs` and `service_wait` for the
Queue tab. A profile may override a probe with `[services.<name>] port | host | url | enabled`.
`kilo_config.track_kilo_config(track)` writes a track worktree's `kilo.jsonc` with the MCP servers
its needs allow (see `docs/CLIENT_MANAGER.md` for the map and the Kilo assumptions).

## Setting it up (Victor's workstation)

1. **Foundry:** add a coordinator key. Access → Clients & keys → preset
   **coordinator** fills a role-based persona list: `reviewer` →
   `Foundry-Kilo-Review` (required for normal direct review) and
   `deep_reviewer` → `Foundry-Kilo-Deep-Review`. The key needs no admin scope and
   no `Foundry-Kilo-Local`: the worker and helpers run on Kilo's own key.
   ```yaml
   clients:
     - name: coordinator
       key: "${FOUNDRY_KEY_COORDINATOR}"
       scopes: [inference, orchestration]
       personas: [Foundry-Kilo-Review, Foundry-Kilo-Deep-Review]
   ```
   Allowlists match persona ids exactly: a legacy alias such as
   `Foundry-Kilo-Sonnet` does **not** authorize `Foundry-Kilo-Review`, even
   though both can reach `claude-sonnet-5-5`. Foundry ships
   `Foundry-Kilo-Review` as a default persona (enabled; strict:
   `claude-sonnet-5-5` then `gpt-6.1-sol`; refuses otherwise) but doesn't
   validate it for you: Routing → Personas → validate it once (about five
   subscription calls). `doctor` checks reviewers with the coordinator key and
   the worker/helpers with Kilo's key, and says which allowlist to fix. Suggested
   budget rules: `review-per-attempt` (role reviewer, per run, 2 calls) and a
   per-project daily cap (docs/BUDGETS.md).
2. **Kilo config:** Routing → Personas → Kilo config (or
   `GET /admin/api/personas/kilo-config`) gives the provider block plus
   `enabled_providers: ["foundry"]` and `subagent_depth: 1`. Merge them into
   `C:\Roblox\AnimalUprising\kilo.jsonc`. For unattended runs also allow
   `bash`, `edit` and `read` in its `permission` block. The coordinator adds
   its denials per session.
3. **Start Kilo headless** (separate from the VS Code extension's own server):
   ```powershell
   $env:KILO_SERVER_PASSWORD = "<a password>"
   kilo serve --port 4096 --hostname 127.0.0.1
   ```
4. **Environment for the coordinator:**
   ```powershell
   $env:FOUNDRY_COORD_PROFILES = "C:\Users\owner\OneDrive\Documents\ClaudeCode\Foundry-Router\foundry_coordinator\projects"
   $env:FOUNDRY_COORDINATOR_KEY = "<the coordinator key>"
   $env:KILO_SERVER_PASSWORD = "<same password>"
   cd C:\Users\owner\OneDrive\Documents\ClaudeCode\Foundry-Router
   py -3 -m foundry_coordinator doctor animaluprising
   ```
   `doctor` is read-only. It checks the profile, the task source, git, Kilo
   (reachable, provider, `enabled_providers`, `subagent_depth`), Foundry
   (every role's persona offered, routing, validation) and the project (rule
   amendment present, `done_check.py`, hooks, Lune).
5. **AnimalUprising only:** apply `projects/animaluprising/RULE_AMENDMENT.md`
   through an HK sprint. Until `AGENT_RULES.md` contains
   `COORDINATOR-ADVANCEMENT`, the coordinator refuses to start any sprint.
6. **Approve a pilot queue** (non-visual first), then run:
   ```powershell
   py -3 -m foundry_coordinator queue approve animaluprising <ID> --by victor --note "pilot 1"
   py -3 -m foundry_coordinator queue approve animaluprising <ID2> --deps <ID> --by victor
   py -3 -m foundry_coordinator run --until-settled     # or `run` to keep going
   ```

## Operating it

| Command | |
|---|---|
| `status` / `status --json` | every task, its state, attempt, commit, what it waits on; held locks |
| `history P T` | transitions with their evidence |
| `reviews P T` | review results (and rejected ones with the reason) |
| `events [P]` | recent lifecycle events |
| `pause P T --reason ..` | abort the session, keep the state; `resume P T` continues the same session |
| `cancel P T --reason ..` | stop for good, release locks |
| `pause-project P` / `resume-project P` | nothing new starts for that project |
| `unblock P T --resolution .. [--reset-attempts]` | after fixing a blocker |
| `answer P T <text>` | answer the session's question; it continues |
| `approve P T --kind visual --by victor` | approval bound to the current revision and artifact hashes |
| `reject P T --by victor --finding ".."` | back to a repair session with those findings |
| `bridge` | read-only telemetry bridge for the control center (Kilo + this store → Foundry) |
| `run --control [--telemetry]` | also apply control-center operator actions in this engine loop (and run the bridge) |

The **control center** (Foundry `/ui/control`, reached from Work) shows live transcripts,
helpers, alerts and replies, and sends typed operator actions that this engine applies
itself: [CONTROL_CENTER.md](CONTROL_CENTER.md).

Foundry → Monitor → **Coordinator work** shows tasks, bound sessions (persona asked for,
backend/model that answered, calls, tokens, denials) and events.
Foundry → Routing → **Routes** and **Usage Log → Budgets** show the same calls
by route and by rule.

State lives in `%USERPROFILE%\.foundry-coordinator\coordinator.sqlite`
(or `--state`). Raw check output is under `evidence\<project>\<task>\<commit>\`.
Only one coordinator may run on a store (`run --force` takes over a stale one).

### Training-data capture at closeout

With `[training] enabled = true` in a profile, each task that closes
(COMPLETE, closed awaiting approval, or FAILED) gets a pointer manifest in
`<state>/training-spool/`. The manifest lists the task's sessions, SHAs,
verification sets, evidence, reviews and approvals; it holds no prompts or
outputs. `python -m foundry_training queue` processes the spool
asynchronously. `[training.capture] on_failure` (ignore | warn | hold)
decides whether a failed manifest write is ignored, recorded as an event
(the default), or holds the task in CLOSING until it succeeds. See
[TRAINING_DATA.md](TRAINING_DATA.md).

## Registering another game

Project profiles are machine-specific (workspace paths, Foundry URL, model
personas, which optional features run), so `projects/*/project.toml` is
git-ignored and each project commits a `project.example.toml` instead. For
AnimalUprising, copy `foundry_coordinator/projects/animaluprising/project.example.toml`
to `project.toml` in the same folder and change the lines marked `EDIT:`;
sections marked `OPTIONAL` say what they cost or change.

For a new game, copy `contrib/coordinator-pilot/fixture-game/project.toml.template` to
`foundry_coordinator/projects/<id>/project.toml` (or any folder in
`FOUNDRY_COORD_PROFILES`) and fill in:

- `id`, `name`, `version`;
- `[workspace]`: `path`, `allowed_dirs`, `branch`, `remote`;
- `[tasks]`: `source = "json"` with a `file` listing
  `{id, title, spec | spec_file, scope, deps, tags}`, or an `[adapter] module`;
- `[client]`: Kilo URL, `password_env`, provider, agent, permissions;
- `[roles]`: implementer, reviewer, deep_reviewer, visual_reviewer,
  image_generator, researcher → Foundry personas;
- `[foundry]`: `url`, `key_env`;
- `[[verify.checks]]`: name, command, `pass_regex` / `fail_regex`, `phase`
  (verify | closeout), `required`, `evidence`;
- `[review]`, `[approval]` rules (`match` tag, `kind`, `stage`, `artifacts`),
  `[publish]` (`none` | `push`; the coordinator pushes after closeout verification and no
  session ever pushes, so the old `verify_only` reads as `push`; force and tags are refused),
  `[limits]`, `[resources] exclusive`, `[closeout]` (`mode`, `exempt_paths`),
  `[commit]`.

Secrets are never in a profile: give the **name** of an environment variable
(`key_env`, `password_env`). A literal secret-looking value is refused when
the profile loads. A project with its own document formats or tools adds a
small adapter subclassing `GenericAdapter`
(`projects/animaluprising/adapter.py` is the example). The engine doesn't
change.

## Rollback

- **Stop:** Ctrl+C in `run` (state is saved), or `pause-project`. Running
  sessions can be paused (`pause P T`) or cancelled.
- **Turn it off entirely:** stop running `foundry_coordinator`. Nothing in
  Kilo, Cline, the game repository or Foundry depends on it. Foundry's work
  bindings just stop arriving; existing personas and routes are unchanged.
- **Undo a task's commits:** the coordinator never rewrites history. Revert
  by hand (`git revert`). Its pushes are plain fast-forward pushes and are
  recorded in `ops`.
- **Foundry changes in this release** are additive: new tables
  (`work_sessions`, `work_tasks`, `work_events`), new nullable columns on
  `request_log` / `usage_events`, a new client scope. To roll back Foundry,
  check out the previous version; the extra tables and columns are ignored.
- **AnimalUprising:** the amendment is an ordinary flagged rules change.
  Revert its HK commit to return to manual kickoffs.

## Limitations (as of this release)

- **Studio-side gate steps are run by the coding session**, through Studio
  MCP. The coordinator verifies the gate's verdict and that it ran at the
  committed code (R-C). It doesn't drive Studio itself and can't check that
  the pasted Studio lines are genuine beyond their mechanical format. The
  project's raw-evidence rules (§13) remain the control.
- **Not run against your real backends yet.** The live pilot used mock models
  (docs/COORDINATOR_REPORT.md). The real local model's ability to follow the
  kickoff, Meridian on Claude Max, and the Windows paths are unverified until
  run on the workstation.
- **The model's report is parsed from a fenced block** in its final message.
  Kilo's structured output (`format: json_schema`) exists but isn't used, to
  keep it model-agnostic. The report is advisory anyway.
- **Agent Manager visibility:** sessions created through `kilo serve` appear
  in Kilo's session history, but the VS Code Agent Manager panel shows its own
  server's sessions. Use `status` and Foundry's Work tab.
- **Local edits and Studio operations aren't visible to Foundry.** Only model
  calls are. The Work tab says so.
- **Image generation** is reachable through the existing media tools inside a
  session (`generate_image` / `edit_image`, docs/MEDIA.md). The coordinator
  has no image-specific phase; visual approval is the `approve --kind visual`
  checkpoint.
