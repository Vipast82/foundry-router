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
| `coordinator.scope` | a file outside the task's scope changed. Scope is never widened. |
| `coordinator.clean` | task files have uncommitted changes |
| `coordinator.unrelated_preserved` | uncommitted work that existed before the task was changed, or new stray files appeared |
| `coordinator.published` | the remote branch doesn't equal HEAD after closeout |

Uncommitted work is never discarded. Work in the task's own files that existed
before the task blocks it before any session starts. A task's own leftovers
(a session that forgot to commit) are handed to the repair session.

### Sessions and recovery

- One fresh Kilo session per attempt and per closeout; one task per session.
- Each session is created with metadata `{project, task, run, phase, attempt,
  role}` and denies `agent_manager`, `external_directory`, `webfetch`,
  `websearch` and `doom_loop` (plus the profile's rules).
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
(capped), the verification results with evidence pointers and the project's
extra evidence. The result must be JSON with `sprint_id`,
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
  commits count as the coordinator's for the main sprint's scope checks. A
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
| `scope_unlisted_default` | `"deny"` | Recommended answer of a `scope_request` decision for any other path. |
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
| `slot_auto_fill` | `false` | A free Studio slot starts work by itself (see "Keeping the slots busy"). Off = the status board only says what would start. |
| `slot_auto_fill_minutes` | `5` | A slot must have been free this long before something is started on it. |
| `order_deps_early` | `false` | With `slot_auto_fill`: a sprint may start before a dependency its plan marks `(order)`, when nothing else is ready and the two plans share no file. |
| `merge_window` | `false` | A lane merge waiting in stage `wait` is timed from `merge_wait_since` (stamped once when it starts waiting, not reset when its reason changes). After `merge_window_minutes` the main line yields to it at its next session boundary, for at most `merge_window_hold_max_minutes`; then the main line goes on, with one `merge_window_expired` notice, and the lane cools down for `merge_window_cooldown_minutes`. Off = the landing drain as before (`landing_drain_minutes`, timed from the row's last change). See `docs/NATIVE_OPERATOR_HELPERS.md` 1. |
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
skipped: the task is held (owner `crash_guard:<release>`) until another release runs or it
is resumed by hand. A pass of the coordinator's own cannot be skipped; the alert says so.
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
  another version than the coordinator.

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

`sparse` and `repack` change files on the slot, so they are commands and not automatic
steps: watch the first run on one slot.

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
reported. Switch: `served_model_alert`.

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
   $env:FOUNDRY_COORD_PROFILES = "C:\Users\shock\OneDrive\Documents\ClaudeCode\Foundry-Router\foundry_coordinator\projects"
   $env:FOUNDRY_COORDINATOR_KEY = "<the coordinator key>"
   $env:KILO_SERVER_PASSWORD = "<same password>"
   cd C:\Users\shock\OneDrive\Documents\ClaudeCode\Foundry-Router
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
