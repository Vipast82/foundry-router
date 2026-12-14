# Fast-lane loop in detail

Part of `roblox-fast-lane`. The game's own facts (env prefix, TEST place, gate devices, run-last suites, evidence folder) are in `game.toml`; its own rules are in `docs/rules/GAME_RULES.md`.

## The runner

```
<runner> --repo <workspace from the kickoff> doctor
<runner> --repo <workspace from the kickoff> stories --sprint <ID> [--story <Screen.state> ...]
<runner> --repo <workspace from the kickoff> status --sprint <ID>
```

`<runner>` is the `studio_gate` command line the kickoff prints. Copy it exactly.

- `stories` is your inner loop (seconds per story). `status` only reads a verdict the coordinator produced. `sprint` and `regression` are the coordinator's commands, never yours.
- While the runner holds Studio (it takes the workstation's `studio:<machine>` lock), do not call Studio tools, Assistant subagents or playtests yourself.
- The full gate runs on committed code only. Uncommitted changes make it fail its host checks by design. The gate file `docs/progress/<ID>_gate.json` and `tests/RegressionIndex.lua` are read from HEAD: commit the gate file with your work.
- One runner drives Studio at a time (`.plan/tmp/gate/runner.lock`). A second one prints `GATE <ID> BUSY: ...` and exits 2. Do other plan work (Lune specs, code) and check `status` once per finished step, never in a loop of identical calls. Never delete the lock or start another run. If a killed run left Studio in Play, run `stop-playtest` (same runner prefix, no sprint).
- `--run-id <nonce>` (or env `FOUNDRY_GATE_RUN_ID`) is written into the verdict as `run_id`. The coordinator's gate uses its own nonce, so your runs never count as its verdict.
- Regression suites each run in their own fresh solo playtest. RegressionIndex entries may set `isolation = "shared"`, `setup = {"server.<expr>"}`, `runLast = true`, `rerunAfter = {"<suite>"}` and `waits = {[stepIdx] = seconds}`. Never fix a regression failure by adding these to an entry you were not asked to change.

## Reading the verdict

The runner writes `.plan/tmp/gate/<ID>/<head12>.<mode>.json` (`.sprint.json` for the full gate, `.stories.json` / `.regression.json` for the others), copies it to `latest/<mode>.json` and `latest.json`, and prints `GATE <ID> PASS|FAIL`:

```
{ sprint, head, mode, run_id, checks: [{ id, result, detail, artifacts }], captures: [...], regression: {...} }
```

- `head` must equal your HEAD, and `mode` must be `sprint` for the full gate. A verdict for another revision, or a `stories` run, is not gate evidence.
- Read the checks with `result != "PASS"` first. `detail` names the failing rule (a layout code such as VIEWPORT-CLIP or a touch floor, a wiring assertion, a focus-walk dead end, a console error during mount). `artifacts` points at the capture or log.
- `captures` lists each story x size frame (sizes from `game.toml` `[gate] devices`) with the real capture size. Open the frames a failing check names.
- `regression` lists the affected suites and their tallies. A regression failure in a file you did not touch is yours to report, not to "fix" outside scope.
- Do not copy the JSON into commits or plan files; the runner already logs the summary.

## Red gate in the same session

Passed work is recorded and carried, so a fix round reruns only what failed. The coordinator sends findings back into this session.
- Fix the cause in scope, rerun `stories` for the affected screen (and the Lune specs you touched), commit, and report DONE. The coordinator reruns only the checks that failed or whose files changed.
- Use `rbx-debug` (breakpoints, thread inspection) for a runtime error instead of guessing. An `explore` subagent's answer is a lead; confirm it.
- Never weaken a check, raise a timeout, remove an assertion, skip a story or edit the runner to get PASS.
- After two failed full gates on the same check, stop BLOCKED: `product` with options when the plan does not settle the fix, `tooling` when the runner or Studio is at fault.

## Helper ladder (local-primary sprints)

1. Implement from the guidance.
2. After a step fails twice, request a helper to explain the failure and the approach (still guidance).
3. If it fails again, request a helper draft of that step's patch. Apply it and commit it on its own with `(helper:<unit>)` in the message.
4. Two failed full gates on the sprint: the coordinator hands the sprint to the frontier primary. You never trigger that yourself or switch models.

On a frontier-primary sprint you may apply helper patches after checking each one: it touches only plan files, it compiles against HEAD, its story or spec passes.

## Vision approval

After a green mechanical gate the coordinator's vision reviewer compares the captures with the plan's references and rubric. CHANGES arrive as numbered, located fixes: fix them, rerun the affected stories, commit and report DONE. After one CHANGES round on the same item (the coordinator's `max_vision_rounds`) the coordinator accepts with notes; do not argue or self-approve. The sprint is done when the gate is green and the vision approval is recorded at that revision. The owner's own playtest notes arrive later as small fix sprints.

## Committing

- `git add <explicit paths>` from the plan's file list, then `git commit -m "<ID>: <what changed>"`. Never `git add -A` or `git add .`; never force, rebase, amend or reset. Check `git status --porcelain` and `git show --stat` after.
- A message without the `<ID>: ` prefix is not yours to fix afterwards; the coordinator rewords its own unpushed commits.
- An amendment to a contract or to earlier code is one line in the commit message.
- Remove an old screen only after its replacement passes the gate, in the same sprint, by explicit path.
- Never push. The coordinator pushes after its close checks.

## Stop BLOCKED (never a question to a person)

Nobody answers during a session. Commit safe partial work first, then stop with status BLOCKED and one `blocker_kind`:
- `product`: a contract the plan does not settle, or a product or design decision. Give `options` (2-4 concrete ways) and `recommended`. The coordinator decides, and applies the recommended option when nobody answers in time.
- `tooling`: a doctor failure you cannot fix; the runner, Studio, the sync or MCP misbehaving. No options.
- `user_action`: something only the owner can physically do. Give the exact steps in `blocker`.

A needed file outside the file list is a `SCOPE_REQUEST` block (path and a one-line reason), not a stop: carry on with the steps that do not need it. Do not stop for a routine red check, a slow helper or a quota wait.
