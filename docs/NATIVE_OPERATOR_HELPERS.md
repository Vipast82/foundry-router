# Native operator helpers: design

Status: **approved by the owner on 2026-11-28 and implemented** on branch
`feat/native-operator-helpers`, one commit per feature. Every switch is off. Nothing is released
or deployed. The line numbers below are from `origin/main` 3209067 (v0.181.272), *before* the
change. The live coordinator runs v0.181.271; per the .272 commit message its coordinator code is
the same apart from `__version__`.

**Since then (v0.181.417):** v0.181.372 gave the landing drain a stable `merge_wait_since` of its
own, for the gate too. The merge window's clock is therefore a separate field,
`merge_window_since`, and the drain is unchanged while the switch is off. With it on, only stage
`wait` is the window's; a waiting gate or Studio batch stays with the drain. Where the text below
says `merge_wait_since`, read `merge_window_since`.

Section 7's open questions were not answered, so the implementation takes this design's own
defaults:
* the clock fix is behind `merge_window`;
* the live database was not read;
* the standing budget defaults are `per_day` 4, `total` 12, 360 minutes.

**Section 1.1 caveat:** the engine's tick runs `tracks.tick` (the merge step) before the task
steps, so a main sprint that stays CHANGES_REQUIRED for a whole tick should already let a merge
start. The clock bug is real and fixed, but it is still unproven why the lanes missed those gaps.
The merge window works whatever the cause, because it holds the session boundary, which is what
the script's pause did. The `track_merge_waiting` reasons from 2026-11-27/28 would settle it.

## 0. Why

From 2026-11-27 to 2026-11-28 the operator session ran five helper scripts beside the live
AnimalUprising coordinator (`C:/Roblox/_scratch/`): `merge_window.py`, `budget_keeper.py`,
`lane_conductor.py`, `start_tour1b.py`, plus repairs moved by hand with `tracks start --slot`
and drift notes sent with `add_operator_message`. Sprint-hours spent BLOCKED fell from 52 to
about 4 in a day, and all three slots stayed busy. The scripts only work while an operator
session is open, they read the state database directly, and they drive the coordinator through
CLI subprocesses. This design moves each one into the coordinator. Each feature has its own
switch, **off by default**, so deploying the code changes nothing until a switch is turned on.

Reading the code turned up three things the scripts do not show:

* **The landing drain already exists** (`engine.py:7769` `_landing_drain`, `[automation]
  landing_drain_minutes` = 30). It is supposed to hold the main line for a waiting merge. It
  probably never fired for FIN-6 because of a clock bug (see 1.1).
* **Budget renewal already exists** (`budget_policy.py`: `try_renew`, `try_extend_time`), and so
  does a **`keep_going` standing order** (`orders.py:414`). The keeper filled three gaps they
  leave: they count plan steps as progress but not a Studio gate PASS, renewal is capped at one a
  day, and `keep_going` puts back *any* stop without checking for progress (see 2.1).
* **`slot_auto_fill` already moves queued work onto free slots** (`slotfill.py`). It cannot see
  sprints that were never queued (FIN-6s/s2/s3), which is the conductor's case.

## 1. Merge window: the main line yields between sessions to a waiting lane merge

### 1.1 Current behaviour

* A lane whose sprints are all COMPLETE goes to `merging` with `merge_stage="wait"`
  (`tracks/manager.py:1210-1214`).
* `Merger.step` leaves stage `wait` only when `main_quiescent` is true, meaning no main task is in
  `QUIET_BLOCKERS` = IMPLEMENTING / VERIFYING / REVIEWING / APPROVED / CLOSING
  (`tracks/manager.py:1225-1234`), and the main checkout is clean (`tracks/merge.py:336-347`).
  Otherwise `_wait` records the reason (`tracks/merge.py:374-378`).
* `_landing_drain` (`engine.py:7769-7802`) is meant to make the main line give way. Before a new
  implement session (`engine.py:904-918`) and before a CLOSE session (`engine.py:3636-3649`), a
  main sprint auto-commits its tool-written files, gives back its checkout locks, and waits if a
  merge has been in stage `wait` / `studio_batch` for longer than `landing_drain_minutes`.
* **The probable bug:** the drain measures the wait from `data.merge_wait_since`, falling back to
  the row's `updated_ts` (`engine.py:7790`). Nothing ever writes `merge_wait_since`; a grep finds
  only this read. `updated_ts` is refreshed by every `update_track` (`store.py:365`), and so by
  every `merge_track_data` (`store.py:371-381`). `_wait` writes whenever its reason text changes
  (`tracks/merge.py:375`), and that text names the main sprint's current state ("main sprint
  busy: FIN-6 IMPLEMENTING", then "... VERIFYING", "... REVIEWING"). For a slot lane, the
  away-tracking (`tracks/manager.py:727-766`) and `bring_home` (`tracks/merge.py:325`) write
  the row too. The clock therefore restarts every time FIN-6 changes state, so the wait never
  looks 30 minutes old. `merge_window.log` fits this: vis2a waited from 13:12 to 14:49 and tour1a
  sat in `wait` for hours, yet each went to `rebase` 5 to 55 seconds after the script held FIN-6
  at CHANGES_REQUIRED.
  *To confirm before coding (read-only, with your OK):* the timestamps of the
  `track_merge_waiting` events for vis2a, tour1a and tour1ar on 2026-11-27/28.
* **A second, hidden risk:** once the clock is fixed, the drain has **no upper bound**. A merge
  that cannot leave `wait` for a reason the main line cannot fix (a slot away so `bring_home`
  fails, a dirty checkout, a merge Studio batch waiting on a lease) would hold the main line
  forever. The script capped its hold at 25 minutes (`HOLD_MAX`).

### 1.2 Design

New `[automation]` keys in `foundry_automation/schema.py`, next to `landing_drain_minutes` (line
273), with help texts near line 1028:

| key | default | meaning |
|---|---|---|
| `merge_window` | `false` | Turns the stable wait clock and the bounded hold on. Off: the drain behaves exactly as today. |
| `merge_window_minutes` | `10` | A lane merge that has waited this long in stage `wait` takes the main line's next session boundary. |
| `merge_window_hold_max_minutes` | `25` | The longest the main line yields to one merge. After that the main sprint goes on, the lane gets a cool-down, and an `operator_notice` (`merge_window_expired`) says why the merge did not start. |
| `merge_window_cooldown_minutes` | `60` | How long after an expired hold before the same lane may hold the main line again. |

Changes:

1. **A stable wait clock.** One helper, `Merger._enter_wait(P, row, **extra)`, sets
   `merge_stage="wait"` and stamps `merge_wait_since` only when it is not set yet. It is called
   at every place that enters `wait` today: `tracks/manager.py:1212`, `tracks/merge.py:290`
   (merge requested), `:494` (conflict decision), `:533` (Lead repair done), `:640`, and `:670`.
   Leaving `wait` (`tracks/merge.py:346`) clears `merge_wait_since` and `merge_hold_since`. The
   stamp is always written, which is harmless while the switch is off. The drain only *reads*
   it when the switch is on.
2. **The drain with a bound** (`engine.py:7769`). With `merge_window` on:
   * The lane rule uses `merge_wait_since` (no `updated_ts` fallback) against
     `merge_window_minutes`. Prep-queue landings keep `landing_drain_minutes`.
   * The first time the drain holds for a lane, it stamps `merge_hold_since` on the track.
   * Once the hold is older than `merge_window_hold_max_minutes` while the merge is still in
     `wait`, the drain stops naming that lane: `merge_hold_expired=<ts>`, one notice (with the
     merge's own `merge_wait` reason), and no new hold for `merge_window_cooldown_minutes`.
   * Only stage `wait` takes a hold. `studio_batch` already holds the Studio lease and does not
     need the main checkout.
3. Nothing else changes. The main line still only yields at a session boundary (the two existing
   call sites), so a working session is never cut, the same guarantee the script gave
   ("Never pauses a working session"). No project pause is used, so nothing an operator
   paused gets resumed by accident.

**Board / watch log:** `tracks status` already shows `merge_wait`. It gains `merge_wait_since`,
and while the main line yields, the main sprint's note reads "waiting for track X's merge to land
first (merge window, n/25 min)".

**Tests** (`tests/coordinator/test_merge_window.py`, built from `test_tracks_merge.py`'s fixtures):
* With the switch off, the drain result is unchanged, including the `updated_ts` fallback
  (regression pin).
* `merge_wait_since` survives several `_wait` reason changes, which is the bug reproduced.
* With the switch on: a main sprint at CHANGES_REQUIRED / READY waits after 10 minutes; the merge
  reaches `rebase` on the next tick; FIN-6 starts its session once the stage left `wait`.
* With the switch on and a lane whose `bring_home` fails: the hold expires after 25 minutes, one
  notice, the main sprint goes on, and no new hold comes during the cool-down.
* With the switch on and a working main session (IMPLEMENTING): nothing is held and nothing is
  aborted.
* A dirty main checkout at the boundary: the drain's auto-commit runs, and the merge then finds
  the checkout clean.

## 2. Standing budget orders, gated on progress

### 2.1 Current behaviour

* **Sessions and attempts.** With `[lifecycle] obligations` on (AU), `_lc_budget`
  (`engine.py:5292-5329`) calls `budget_policy.try_renew` when sessions or ordinary attempts run
  out. `try_renew` (`budget_policy.py:112-163`) requires a plan step ticked since the last
  renewal, and at most `budget_renewals_per_day` renewals (default 1, `schema.py:319`). The
  ledger enforces the same in `obligations._require_renewal` (`obligations.py:1356`). Without
  obligations, the plain limit at `engine.py:851-856` has no renewal at all.
* **Time.** `try_extend_time` (`budget_policy.py:205-238`, called at `engine.py:857-866`) adds
  what the open steps need, but only after a step was ticked, and at most the base limit again
  per day.
* **What comes next when they say no.** The stop goes FAILED, the Lead recovery intercepts it
  ("lead recovery: DIAGNOSING ... would have been FAILED: 55 sessions used",
  `budget_keeper.log`), spends its calls, and asks the owner, often overnight.
* **`keep_going` orders** (`orders.py:414-502`) put a BLOCKED / FAILED sprint back with more
  minutes or a budget reset, but: one sprint per order; any stop is put back, not only budget
  stops; there is no progress check; and they act only after the stop, so the Lead's calls are
  already spent.
* **What `budget_keeper.py` does** for six named sprints: only a sessions limit or a
  `max_task_minutes` limit; only with progress since the last grant (a plan step ticked, *or* a
  `studio_calls_done` event with a PASS result); then `unblock --reset-attempts` or
  `extend-time --minutes 360`. Anything else is logged NEEDS OWNER and left alone.

### 2.2 Design: a new standing-order kind `standing_budget`

This fits `orders.py` rather than a new config table. Orders already carry who gave them, their
scope, an end condition, per-day caps, events (`order_added` / `order_action` / `order_done`),
the digest and the watch log, and they are created and cancelled by the owner through
`orders add` / `orders cancel` (`cli.py:34-39`).

```
orders add animaluprising standing_budget --sprints FIN-6,BAL-2,FIN-3b,TOUR-1b,FIN-6s,RDY-1 \
    --minutes 360 --progress plan_step,studio_gate_pass --per-day 4 \
    --until-time 2026-12-05 --by Victor --note 'owner 2026-11-28 "Yes, standing approval"'
```

Params, validated in `orders.add` (`orders.py:207`):
* `sprints`: ids or globs; `*` means the whole project.
* `minutes`: a fixed grant, or `auto` for `budget_policy.suggest_minutes`.
* `progress`: any of `plan_step` (`budget_policy.steps_since`) and `studio_gate_pass` (events
  `studio_calls_done` with `result == "PASS"` since the floor, from `studio_calls.py:1450`).
* `per_day` (default 4) and `gap_minutes` (default 20), as `keep_going` has.
* `total`: the most grants per sprint over the order's life (default 12).
* `until`: `time` / `cancel` / `complete`, where `complete` means every named sprint is COMPLETE.

Switch: `[automation] standing_budget_orders` = **false**. While it is off, `orders add ...
standing_budget` is refused with that reason and the hooks below are inert.

Where it acts. The point is to act **before** the stop, so the Lead spends no calls:
1. **Sessions / attempts.** Ledger projects get a `budget_policy.try_standing(c, P, t, counter)`
   call right after each `try_renew` that returns False (`engine.py:5300` and `:5313`). Projects
   without the ledger get it before the stop at `engine.py:851`.
   * Ledger projects write rows `standing:<counter>:<order_id>:<key>` by actor `standing_budget`.
     `obligations._require_renewal` gets a sibling, `_require_standing`, that checks the actor,
     that an active order covers the sprint, the progress, `per_day` and `total`.
   * Projects without the ledger add a `standing_allowance` to task data. It works like
     `_lead_allowance` (`engine.py:851`): +`max_sessions_per_task` per grant.
2. **Time.** When `try_extend_time` returns a reason (`engine.py:861`),
   `budget_policy.try_standing_time` grants `minutes` through the existing `_grant`
   (`budget_policy.py:194`) with `by="order:<id>"`. So it lands in `task_minutes_grants` and
   shows wherever owner grants show now.
3. **A stop that already happened** (it was stopped before the order existed, or the switch
   was off). `orders.tick` runs every 30 s and handles a `standing_budget` order like
   `_keep_going`, with the same waits: the Lead has a call in flight, an owner decision is open,
   the sprint is held, the project is paused. The differences: it acts only when the stop class
   is a budget class (`decision_policy.BUDGET_TRIGGERS`, `task_minutes`) and the progress check
   passes. Then `c.unblock(..., reset_attempts=True)` or `c.extend_time(...)`, the same calls
   `keep_going` makes (`orders.py:487-494`). `unblock` withdraws the open recovery question
   (`engine.py:4369-4381`).
4. **No progress, or any other blocker:** no grant. One `operator_notice` (`standing_budget_no_
   progress` / `..._other_stop`), throttled with `budget_policy._once`, so the digest says
   "needs owner", as the keeper's log line did.

**Progress floor:** the last grant by this order for this sprint, else the order's creation, else
`budget_epoch(t)`. The script started at three hours before it was started; the native one
starts at the order's creation.

**Reporting:** every grant is an `order_action` event and an `operator_notice` (`kind
standing_budget_granted`, `digest: True`). It names the order, the person who gave it and their
note, the counter or minutes, and the progress (steps ticked, gate PASS run ids), so the morning
digest lists every grant. `orders list` shows grants today and in total per sprint.

**Tests** (`tests/coordinator/test_standing_budget.py`, extending `test_budget_policy.py` and the
orders tests):
* Switch off: `orders add` is refused and the sessions stop goes FAILED as today.
* Switch on, sessions run out with a step ticked: renewed inline, a ledger row, no Lead case.
* Gate PASS only (no step ticked): granted. No progress: not granted, one notice, the stop goes
  on as today.
* Time limit: +360 granted, and `minutes_limit` reads it.
* `per_day`, `gap_minutes` and `total` respected; a sprint outside `sprints` is untouched.
* A BLOCKED sprint with an open owner decision, or a Lead call in flight: no action.
* `until complete` ends the order when all its sprints are COMPLETE.
* A projects-without-ledger variant.

## 3. Planned slot lanes with dependencies

### 3.1 Current behaviour

* `slotfill.step` (`slotfill.py:213-248`, switch `slot_auto_fill`, off) starts the first
  *queued* sprint that can go on a free slot (`slotfill.py:104-176`). A sprint that was never
  approved is not on the queue, so it never appears.
* `tracks create` + `tracks start` (`tracks/manager.py:479`, `:827-871`) need a slot named now, and
  `create` cuts the branch from master at creation time. A lane created early has a stale base
  and binds the slot it names: `free_slots` counts `planned` rows as bound (`slotfill.py:56-63`,
  `LIVE_STATES` at `tracks/manager.py:42`).
* `lane_conductor.py` waited for FS-1b, VIS-2a, VIS-2b, FIN-3b, TOUR-1a, TOUR-1b and BAL-2 to be
  COMPLETE with no live lane (meaning merged) and for the sprint's plan to be on master, then
  ran `tracks start --slot <first free>`. For FIN-6s it then ran `queue approve RDY-1 --deps
  FIN-6s`. `start_tour1b.py` did the same for one lane and one pinned slot.

### 3.2 Design: lane plans

A **lane plan** is a stored intention, not a track row, so it binds no slot and cuts no branch
until it starts. It is kept in `meta` under `lane_plans:<project>` (JSON list, same store as
`track_plan:*`, `tracks/manager.py` propose):

```
{"lane": "fin6s2", "sprints": ["FIN-6s2"], "after": ["FS-1b", "VIS-2a", ...],
 "slot": "any" | "slot-2", "then_approve": [{"task": "RDY-1", "deps": ["FIN-6s"]}],
 "by": "Victor", "note": "...", "ts": ..., "status": "waiting" | "started" | "dropped",
 "started": {"ts", "slot", "track"}}
```

CLI (in `cli.py` next to `tracks start`, `cli.py:943-960`; router-writable like the other
`tracks` verbs at `cli.py:374`):
```
tracks plan   PROJECT LANE SPRINT[,SPRINT...] --after A,B [--slot any|ID] [--then-approve T:DEP,DEP] [--by NAME] [--note TEXT]
tracks plans  PROJECT
tracks unplan PROJECT LANE [--by NAME]
```
Writing a plan *is* the approval to start it, as `tracks start` is today. Plans can be written
while the switch is off; the board then shows "would start".

Switch: `[automation] planned_lanes` = **false**.

Start rule, checked in `slotfill.step` before the queue pick, once a minute, one start per
minute. A lane plan starts when **all** of these hold (the conductor's checks):
* the switch is on, the project is not paused, an agent seat is free (`tm.agents_running() <
  tm.max_agents()`);
* no sprint of the plan is COMPLETE / CANCELLED or already on a live lane;
* every `after` sprint is COMPLETE and on no live lane (its lane merged);
* the plan file of each sprint is on the project branch. That is the adapter's `plan_path(sid)`
  (new optional adapter hook; AU: `docs/progress/<id>_PLAN.md`), checked with `git cat-file -e
  <branch>:<path>` in the main workspace;
* no sprint is workstation-only (`board._workstation_only`, `[automation]
  workstation_only_sprints`);
* a slot is free (`slotfill.free_slots`): the named one, or the first free one for `any`.
  `slot_auto_fill_minutes` dwell does **not** apply (the plan was explicit).

Start: `tm.create(P, lane, sprints, None, "lane_plan", slot=slot)` + `tm.start(...)`, the same
calls `slotfill._start` uses (`slotfill.py:256-297`). Then each `then_approve` goes through
`c.approve(pid, task, deps, by, note)`, skipped if the task already exists. Event
`planned_lane_started` (digest, watch log). A refusal (`TrackError`) is an event, and the plan
stays `waiting` with a 30-minute back-off like `REFUSED_AGAIN_S`.

The board (`slotfill.state`, `board.py`) shows each waiting plan with the first condition still
open ("waits for TOUR-1b's lane to merge"). Sprints named in a waiting plan are skipped by
`slotfill.pick`, so a queued one cannot be taken by the generic rule first.

**Tests** (`tests/coordinator/test_planned_lanes.py`, reusing `test_slotfill.py`'s fake slots):
* Switch off: nothing starts; `state()` shows "would start".
* Each condition alone blocks: an after-sprint is COMPLETE but its lane is still merging; the
  plan is not on master; no free slot; max_agents is full; workstation-only; paused.
* Every condition met: it starts on the named slot or the first free one, and a second plan
  waits for the next free slot.
* `then_approve` runs once.
* No double start across ticks or after a restart, because the meta status is re-read.
* `unplan` drops it; a plan whose sprint got queued and started elsewhere is marked `started`
  by someone else.

## 4. A failed lane merge gate's Lead repair goes to a free slot

### 4.1 Current behaviour

When a lane's merge Studio batch is red, `Merger._batch_end` (`tracks/merge.py:1113-1142`) calls
`_repair_red` (`tracks/merge.py:1146-1194`, switch `merge_red_repair`). That reopens each red
sprint on the **main** queue: `engine.repair_reopen` (`engine.py:287-317`) sets it to QUEUED with
attempt 0, `track=""`, and the failing rows as a Lead assignment. Then the lane fails. On the main
queue the repair waits behind the running main sprint (one started main sprint at a time,
`engine.py:7804-7849`). On 2026-11-28 the operator moved TOUR-1a's repair with `tracks start
--slot` (lane `tour1ar`), which `_movable` allows because the reopened sprint has attempt 0 and
no session (`tracks/manager.py:768-777`). `slot_auto_fill`, when on, could also pick it up, but
only after the 5-minute dwell, only when its plan shares no file with another open sprint, and
not when it is the first runnable main sprint while the main line is free
(`slotfill.py:124-141`).

### 4.2 Design

Switch: `[automation] merge_red_repair_slot` = **false**. It only acts when `merge_red_repair` is
on too.

In `_repair_red`, after the reopen loop (`tracks/merge.py:1192`), when the switch is on:
* Take the reopened sprints (`out`, already in batch/dependency order). If any is
  workstation-only, the repair stays on the main line. (Implementation note: the design first
  kept a studio-less lane's repair on the main line too. That was dropped, because the merge
  Studio batch runs on the workstation for every lane, so a lane's own slot says nothing about
  where its repair can run.)
* Find a free slot (`slotfill.free_slots`) and a free agent seat. Run the clash check from
  `slotfill._clash` against open sprints other than these. If no slot is free, a seat is full, or
  a plan clashes, nothing changes from today: the repair stays on the main line, and the reason
  goes in the `track_studio_repair` event.
* Otherwise create one repair lane `<lane>r` (`<lane>r2`, ... via `slotfill._lane_name`) holding
  those sprints in order, bound to that slot, and start it (`tm.create` + `tm.start`). Prefer the
  failed lane's own slot when it is free, because its Studio place copy is warm. Event
  `merge_repair_on_slot`, and the lane's failure text says "Lead repair on slot-2 (lane
  tour1ar)" instead of "on main".
* The repair lane merges like any lane, and its merge gate re-runs the red rows.

A repair that went to the main line because no slot was free stays there. `slot_auto_fill`, if on,
may still move it later under its own rules. I do not propose a "wait for a slot" timer, because
it would leave the repair unowned.

**Tests** (in `tests/coordinator/test_tracks_merge.py`):
* Switch off: reopened on main, as today (pin).
* Switch on with a free slot: lane `<lane>r` running on that slot holding the sprints in order,
  attempt 0, Lead assignment kept.
* The failed lane's slot is preferred.
* No slot free / workstation-only / clash / `merge_red_repair` off: stays on main, with the
  reason in the event.
* Two reopened sprints with a dependency go on one lane in order.

## 5. Pre-merge drift: a trial merge per running lane

### 5.1 Current behaviour

A lane meets master only at merge time (`Merger._rebase`, `tracks/merge.py:384-430`). There,
`_resolve_memory_conflicts` (`tracks/merge.py:168-210`) resolves conflicts that touch only
`docs/memory/**`, the union files and the counted specs (`union_safe`, `tracks/merge.py:73-75`,
lists at `:55-69`), plus count-pin files (`tracks/pins.py`). Anything else is a conflict
decision and a Lead repair. Lanes that ran for days drifted hundreds of commits. The operator
queued `next_session` messages ("merge master into this lane now"), which the engine adds to the
lane sprint's next prompt (`store.add_operator_message`, `store.py:691`; delivered at
`engine.py:4707`). A lane that already merged master is integrated by merge, not rebase
(`tracks/merge.py:398-402`), so merging early is safe.

### 5.2 Design

New keys:

| key | default | meaning |
|---|---|---|
| `lane_drift_check` | `false` | Turns the check on. |
| `lane_drift_every_minutes` | `60` | How often each running lane is checked. |
| `lane_drift_min_behind` | `25` | Commits master must be ahead of the lane's merge base before a message is sent. |

Once per lane per interval (in `TrackManager._tick_track`, `tracks/manager.py:1178`, only for
state `running`), in a background thread like `slotkeep`'s jobs so the tick never waits on git:
* The lane tip is the track branch for a local lane, or the fetched mirror `refs/lanes/<host>/
  <name>` for a slot lane (kept fresh by `lane_fetch`, `tracks/manager.py:681`). The slot is
  never contacted.
* `behind = git rev-list --count <tip>..<branch>`. Below `lane_drift_min_behind`, stop.
* `git merge-tree --write-tree --name-only --no-messages <branch> <tip>` runs in the main
  workspace (needs git ≥ 2.38; the workstation has 2.55). It writes objects only and changes no
  ref, index or worktree. Exit 0 means a clean merge; exit 1 means the conflicted paths follow
  the tree id.
* Conflicted paths that `union_safe` covers, or that are count-pin files, are not counted (the
  merge resolves those itself). What is left are the real conflicts.
* Real conflicts with a set of files not already reported for this lane: queue one
  `next_session` message for the lane's current sprint, with action id
  `internal:drift:<track>:<sha1(files)[:10]>` (idempotent, `store.py:691-700`). The text:
  "master is N commits ahead of this lane and a trial merge conflicts in A, B, C. Before your
  next step: `git merge master`, resolve those files keeping both sides' intent, run the
  sprint's checks, commit the merge. Do not rebase." Event `lane_drift` with behind count,
  files, and whether a message was queued. The board shows "drift: N behind, k conflicts".
* No message while the sprint is APPROVED / CLOSING, because its merge is near and the merge
  stage handles it. If a message for the same file set is still queued (undelivered), the next
  one is skipped.

**Tests** (`tests/coordinator/test_lane_drift.py`, on a real temporary git repo):
* A clean trial merge: no message.
* A conflict only in `docs/memory/x.md` or a count pin: no message.
* A conflict in `src/a.luau`: one message; the same set again: no second message; a new file
  added to the set: a new message.
* Below `min_behind`: nothing.
* A slot lane is read from `refs/lanes/...` with no ssh.
* The repository's refs, index and worktree are unchanged after the check.
* Switch off: nothing runs.

## 6. Rollout and rollback

**Build** (after approval): on branch `feat/native-operator-helpers` from this design branch,
one commit per feature (1, 2, 3, 4, 5), each with its tests, docs (`docs/COORDINATOR.md`
automation table near line 286, `RELEASE_NOTES.md`) and the help texts for the new keys. Run the
gate in parts as usual: tests without coordinator, `tests/coordinator` in halves,
`test_animaluprising.py`. Then one release tag. No `--no-verify`, no force push.

**Deploy:** by you or the operator through the normal release path to `foundry-deploy`. With every
switch off, the release changes no behaviour. The `merge_wait_since` stamp is written but not
read, which is all that changes. A coordinator restart is needed only to load the code. That is
your call; this work never restarts the coordinator.

**Switch on one feature at a time.** Each step first stops the matching helper script, so the
script and the native feature never both act:

| step | stop first | then |
|---|---|---|
| 1 | `merge_window.py`, and the merge-window part of `lane_conductor.py` | `merge_window = true`. Watch the next lane reach `rebase` within about 10 min + one FIN-6 boundary. |
| 2 | `budget_keeper.py` | `standing_budget_orders = true`; `orders add ... standing_budget` with your 2026-11-28 approval text as the note. |
| 3 | `lane_conductor.py`, `start_tour1b.py` | `planned_lanes = true`; `tracks plan` entries for whatever is still waiting (e.g. FIN-6s with `--then-approve RDY-1:FIN-6s`). |
| 4 | (manual `tracks start --slot` for repairs) | `merge_red_repair_slot = true`. |
| 5 | (manual drift messages) | `lane_drift_check = true`. |

**Rollback**, per feature: set its switch to false (or cancel the standing order), and the
behaviour is exactly today's. Code rollback: deploy the previous tag. What stays behind is
harmless:
* `merge_wait_since` / `merge_hold_*` in track data, ignored;
* `lane_plans:*` meta, inert;
* `standing:*` ledger rows and `order:*` time grants, append-only history; the budget they gave
  stays given;
* drift messages already queued, which can be withdrawn before delivery like any operator
  message (`control.py:1260`).

If a feature acts wrongly, the helper script can be restarted beside the switched-off feature as
it ran before.

## 7. Decisions for the owner

1. **Approve the design**, or name the features to drop or change.
2. **The drain clock fix (1.2.1) behind the switch, or unconditional?** It fixes a bug in a rule
   that is already on (`landing_drain_minutes` 30). This design ships it behind `merge_window`, as
   the brief asked; once it is proven it could become the default.
3. **The read-only check in 1.1:** may the `track_merge_waiting` events of 2026-11-27/28 be read
   from the live database (`mode=ro`) to confirm the clock bug before coding? This design was
   written without touching the state folder.
4. **Standing budget defaults:** `per_day` 4, `total` 12, minutes 360 (the keeper's figure), or
   others.

Estimate: about 1.5 to 2 days of implementation and tests for the five features. Feature 2 (orders
+ ledger) and feature 5 (git) are the largest.
