# {{GAME_NAME}} sprints

Sprint specs. One `### <ID>` block per sprint. The run order lives in `docs/MASTER_ORDER.md`, not here.
A game may split tracks into `docs/SPRINTS_<TRACK>.md`; the guard tools read every `docs/SPRINTS*.md`.

`python tools/guard/plan_new.py <ID>` turns a block into `docs/progress/<ID>_PLAN.md`. It reads these fields:

- `**Tier:**` A, B or C, `**Depends on:**`, `**Regression:**` (none, a subset name, or full)
- `**Read first:**` the files and rules to read before starting
- `**Deliverables:**` the backticked paths the sprint creates or changes
- `**Spec:**` what to build, in plain words
- `**Acceptance:**` the checks, separated by ` · `

The block below is the sample that ships with the kit. Replace it with the game's first real sprint.

### SAMPLE-1 — Sample counter service
**Tier:** A · **Depends on:** none · **Regression:** subset `sample`
**Read first:** `docs/ARCHITECTURE.md`; `docs/playbooks/PB2_LUAU_PATTERNS.md`.
**Deliverables:** `src/server/Services/SampleService.lua` · `tests/checks/SampleService_check.lua` · `tests/lune/specs/SampleService.spec.luau`
**Spec:** a server service that keeps a per-player counter, refuses bad amounts and drops the counter when the player leaves.
**Acceptance:** bump adds a whole amount · a bad amount is refused and changes nothing · the total is capped · a leaving player's counter is dropped
