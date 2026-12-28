# Checks first: agree what "done" means before the build

Plan of 2026-12-22. Victor asked for it the same day ("Yes, plan it") and answered its decisions the same day (at the
end). Approved to build: part 0 and part 1. Parts 2 to 5 wait for the result of part 1. Part 0 is built (v0.181.380). Part 1 is built (v0.181.381) and has not been run: it waits for Foundry on the workstation.

## The rule

Before a code sprint's first building session, the sprint's checks are written, read by a second pair of eyes and
locked. The building session cannot change them. The sprint is done when they pass.

## Where it comes from

- Anthropic's guide "Rethinking Claude Code best practices" (claude.dev blog, 2026-12-16), section "Add checks Claude
  has to pass": write the acceptance tests first, review them (they are much shorter than the finished change), commit
  them, deny edits to them.
- A test of that section by the channel The Dark Factory (video oy8YqufORNo). One vague request with ten rules the model
  never saw, an exam of 25 questions, three tries per setup:

| Setup | Qwen 4 35B (local) | Sonnet 5.5 |
|---|---|---|
| No checklist | 15, 15, 15 | 15, 15, 15 |
| Someone reads the finished work | 25, 15, 24 | 19, 19, 24 |
| Checklist first, read once, locked | 23, 24, 24 | 24, 24, 22 |

  It cost about three times the wait. On four jobs where every rule was written down it changed nothing. It is a small
  test: one kind of job, three tries each, a model standing in for the person who reads the list, jobs of minutes.
- Our own review of 2026-12-21 ranked held-back acceptance tests 3rd and
  test-first 7th, and said it had found no measured comparison. This video is one, a small one. So this plan measures
  before it switches anything on for good.

## What the factory does today

Already there:

- A session's "done" is never evidence. The coordinator runs the checks itself and sends failures back, with limits.
- A persona that did not write the code reviews the finished work.
- For pictures the idea is already built (`pictures.py`, `picture_review_ends`): the reviewer writes what the
  screenshots must show before the first session, and later looks check only that list.
- `second_look` (off by default, on for a new Roblox game) has a third persona judge lowered expectations after an
  approval.

Missing:

1. **No step writes tests before the code.** The kit's playbook says "write the test before the feature body", and the
   plan template says "before or with the code". Nothing checks it.
2. **Nothing is locked.** The default scope rules hand the building session its own plan (the acceptance lines are in
   it), its own check file and the test index with the expected pass counts. `second_look` skips a check file the
   sprint made itself.
3. **The test row of `done_check` is thin.** A check file must exist, be committed and contain the word "negative". It
   does not ask for one check per acceptance line.
4. **Most acceptance lines do not reach the prompt or the checks.** The adapter reads the headings "Acceptance",
   "Acceptance lines" and "Acceptance criteria" only when nothing follows on the line. 362 of AnimalUprising's 470
   plans with an acceptance section have text after it ("## Acceptance (each line = one `PASS:` line ...)"), and the
   kit's own `plan_new.py` writes such a heading too. For those the short spec in the prompt has an empty acceptance
   part and no `build.accept.*` duty is made. (Already on Victor's list of open decisions.)
5. **An acceptance line in plain words has no machine evidence.** The reviewer judges it at the end, which is the
   setup that was hit and miss in the video.

## Part 0. Read the acceptance headings (comes first)

`_accept_section` and `_ACCEPT_HEADING` in `foundry_coordinator/projects/roblox/adapter.py` accept text in brackets
after the heading, and `_section(plan, "Steps")` likewise. Without this there is no list to write checks from.

This changes what AnimalUprising's sessions are told: 362 plans get their acceptance lines in the short spec, and
their sprints get one duty per line. A sprint that an earlier version started keeps the reading it started with: the
duty list is filled in again before every session, so v0.181.380 keeps the list of those sprints (`plan_reading.py`).
It also reads the whole section, up to 8,000 characters, not only its first 3,000. Tests:
the six heading forms found in AnimalUprising, each read; a heading that only starts with the word ("## Acceptance
tests of the old gate") is not taken for it.

## Part 1. Measure on paper first (no game changes)

Cheap, and it answers "would it have helped here" before anything is built into the life cycle.

The replay set (`replayset.py`, `replay_set`) already keeps past sprints of a game whose review found a real fault, and
clean ones, and can ask two sides the same cases several times and say whether a difference is above the noise. It has
two questions today, `review` and `build`. This part adds a third side to compare, not a new machine:

- **The list.** For each case the building persona gets the plan only and writes the checks it would agree to. The
  reviewing persona reads them against the plan and adds what is missing, one round.
- **Question A, does the list name the fault?** For the fault cases a judge persona gets the list and the fault the
  review found later: would a check on this list have failed on it? A sample of its answers is labelled by hand
  before the judge is trusted (the rule from `score-the-checker-against-real-answers`).
- **Question B, does the work get better?** The existing `build` question, one side as today and one side with the
  agreed list in the prompt. How many results come back without a blocker or major fault.
- Result on the Quality page: faults named of N, lines the reader added, the two build sides with their spread,
  tokens per case. The replay set's own rule holds: a difference counts only above twice its standard error.

Model calls through the router only; no session, no commit in the game. It needs the coordinator running on the
workstation and `replay_set` on for AnimalUprising. If the lists name few of the faults and the build side is no
better, parts 2 to 5 are not worth their wait and the plan stops here with that result.

## Part 2. The step

Setting `checks_first` in `[automation]`: `off` (default), `trial`, `on`. A sprint takes part when it is tier A or B,
its plan has acceptance lines, and it has not started. Tier C, asset and picture sprints do not (they have the picture
list). A plan line `Checks first: no` takes one sprint out, with the reason on the same line.

Before the first building session, in `_start_implementation`, where the picture list is agreed today:

1. **A checks session.** The implementer's persona, in the sprint's checkout, with an edit scope of the check files
   only: `tests/checks/<ID>_check.lua`, the Lune specs and negative controls the plan lists, the sprint's row of the
   test index. Not `src/`. Its prompt, in short: write one check per acceptance line and the edge cases a quick fix
   would miss; test from outside, through what a player or another module sees, so that any good solution passes; keep
   it small because someone reads all of it; list which fail today and why; then stop.
2. **A check by the coordinator, no model.** Every acceptance line has at least one check that names it (C1, C2 ... as
   `plan_new.py` numbers them; for older plans the line's own label). A negative control is there. The Lune specs run
   and the new ones fail (red first; a spec that passes before the code exists proves nothing). The check file is not
   run in Studio at this point: see decision 3.
3. **One read by the reviewer.** A model call like the picture list's, to the project's reviewer persona, never the
   one that wrote the checks: the plan's goal and acceptance lines beside the checks. It answers with what is missing
   and what is backwards, as a short list, or "nothing". One round: the list goes back into the checks session once.
   If the reviewer does not answer in time, the sprint goes on with the checks as they are and says so in its record
   (the picture list does the same).
4. **The lock.** The coordinator records the commit and a hash of each check file, of the acceptance section of the
   plan and of the sprint's index row (`tasks.data.checks_first`). Event `checks_agreed`.

The building session then starts as today. Its first prompt gets a short section: the checks are agreed and locked,
where they are, and what to do when one looks wrong (part 3). The generic project adapter gets the same step with two
profile keys, where the acceptance tests live and the command that runs them; only the Roblox adapter is filled in
at first.

Cost: one more session and one model call per sprint. The video measured about three times the wait on jobs of
minutes; on sprints of hours the share should be smaller, and part 5 measures it.

## Part 3. The lock

Three places, because each one alone has a gap:

- **Session rules.** From the lock on, the building session's edit rules deny the locked files (after the scope's
  allow rules, since the last matching rule wins). This stops the file tools, not a shell command.
- **After every session.** The coordinator compares the locked files at the session's commit with the recorded hashes.
  A difference is a finding of its own ("a locked check was changed"), the sprint goes back, and the next session is
  told to restore them from the lock commit. Added checks are allowed: new lines and new functions, never a changed or
  removed locked one. The index row may expect more passes than at the lock, never fewer.
- **`second_look`.** With checks first on, a check file the sprint made itself is no longer exempt from the lock
  commit onward.

**When a locked check is wrong.** The session does not work around it. It ends its turn with a `CHECK_CHANGE_REQUEST`
in its report: which check, what is wrong, what it should say. One model call decides, by a persona that is neither an
author nor the Lead (the choice `second_look` already makes). Yes: the coordinator lets a checks session make exactly
that change and locks again. No: the reason goes back. At most two requests a sprint; a third goes to the owner. Every
request and answer is an event and shows on the sprint's page.

## Part 4. What "done" asks for

- `done_check.py` in the kit (TEST row, tiers A and B): one check per acceptance line by its label, not only the word
  "negative". The kit's playbook and `plan_new.py` say "before the code" where they say "before or with".
- The coordinator's duties: a `build.accept.<label>` duty whose line has a check of that label gets the check's PASS
  line at the reviewed commit as its evidence. A line with no check stays the reviewer's, as today.
- The reviewer's prompt gets one line when checks were agreed: the checks were read before the build, so say whether
  the work solves the problem or only the cases they cover.

AnimalUprising's own `done_check.py` is AnimalUprising's file; changing it is a sprint there, with Victor's OK, and is
not part of this plan. The coordinator's side works without it.

## Part 5. The trial

`checks_first = "trial"`: every second sprint that could take part gets the step, by its place in the queue, so the
two groups are alike. Per sprint the quality record keeps: with or without, passed the first review or not, review
rounds, building sessions, hours from start to complete, check change requests and their answers, lock findings,
tokens. Automation -> Quality shows the two groups side by side.

No conclusion before 20 finished sprints in each group. After that Victor decides: `on`, `off`, or on for some kinds
of sprint.

## Settings and pages

- `checks_first` (off / trial / on) and `checks_first_persona` (who reads the checks; empty = the project's reviewer),
  in `foundry_automation/schema.py` with their help texts, on the Automation settings page, and in the POST
  allow-list. Off by default, also for a new Roblox game until the trial has a result.
- The sprint's page: the agreed checks with the reader's note, the lock commit, and each change request with its
  answer.
- `project.example.toml` of the Roblox kit: the setting, off, with one line on what it does.

## Tests

Each of these as a test that fails without the change:

- the heading forms of part 0;
- a tier C sprint, a started sprint and a plan with `Checks first: no` skip the step;
- the checks session's scope holds the check files and not `src/`;
- an acceptance line without a check stops the lock, with the line named;
- a new Lune spec that passes before the build stops the lock;
- the reader is never the persona that wrote the checks; no answer in time lets the sprint go on and records it;
- after the lock: an edit rule denies the file; a changed locked check found after a session sends the sprint back;
  an added check does not; a lowered expected count does;
- a change request: yes lets exactly that change through and locks again, no does not, the third goes to the owner;
- with the setting off, the prompts, rules and duties of a sprint are byte for byte what they are today;
- the setting is saved from the page (the entry point, not only the function behind it).

## Order and size

1. Part 0, alone, as its own release (it stands by itself and is already an open decision).
2. Part 1, the paper measure: a small release (one more side on the replay set), then a result for Victor.
3. Parts 2 to 5 together, behind the switch, off.
4. The trial on AnimalUprising, when its sprints run again.

After v0.181.379. Parts 2 to 5 are about the size of the picture-review release (v0.181.373).

## Not in this plan

- Two smaller ideas of the same guide: at most five minor remarks per review so that fix rounds end, and a sweep every
  few weeks that turns faults which got through twice into checks.
- Held-back checks the building session never sees (ranked 3rd in our review). The player walk already works that way.
- Running the new checks in Studio before the build (decision 3).

## Decisions (Victor, 2026-12-22)

His answers: go-ahead "Fix, then measure"; headings "Yes, fix it"; Studio run "Not at first"; check changes
"Independent persona". Decision 5 was not asked and stands as recommended until he says otherwise.

1. **Read the bracketed acceptance headings (part 0)?** It changes what AnimalUprising's sessions are told from the
   next sprint on. **Decided: yes.** Without it the step has nothing to start from, and today's sprints are judged
   against lines their prompt left out.
2. **Measure on paper first (part 1), or build straight away?** **Decided: measure first; parts 2 to 5 are built only if it shows a gain.** It costs model calls only
   and can save the whole build. It waits until Foundry runs on the workstation again.
3. **Must the new checks fail in Studio before the build?** It is the honest "red first", and it costs one more Studio
   gate per sprint on a slot. **Decided: not at first.** Lune specs run red first; the Studio check file is counted
   and read, and its first run is the sprint's gate as today.
4. **Who answers a check change request?** **Decided: a persona that is neither an author nor the Lead, twice per
   sprint, then Victor.**
5. **Who writes the checks?** Recommended: the implementer's persona, as in the video and the guide; the reviewer
   reads them. The other choice is the `test_design` helper, which exists but only gives advice today.
