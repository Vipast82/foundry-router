---
name: roblox-fast-lane
description: Run a fast-lane sprint of a Roblox game on the Foundry kit in one coding session - one-page plan, the studio_gate stories loop, verdict JSON, red-gate fixes, the helper ladder, explicit-path commits and the fast-lane rules card. Load when the coordinator kickoff names a fast-lane task.
---

# Fast-lane sprint

A fast-lane sprint is one long session (2-4 h). The coordinator starts it, verifies it with the `studio_gate` runner and keeps it alive across red gates. You are the primary: the only writer, and the only Studio controller outside the runner. This skill and `docs/rules/FAST_LANE_RULES.md` replace `AGENT_RULES.md` for this task; the full rules still govern anything outside the fast lane. `docs/rules/GAME_RULES.md` (the game's own rules) always applies.

## Start (about 10 minutes)
1. Read the whole one-page plan the kickoff names: Goal, Screens, Files this sprint may change, Contracts used, Stories, Wiring checks, Affected suites, Done when, Carry-over fixes, Decisions needed. That is the whole spec.
2. `git status` and `git log -3`; keep unrelated working changes.
3. Check every contract the plan lists against the current source (remote declarations in `src/shared/Net/Remotes.lua`, the server handler, payload shape, reason codes). If source and plan disagree, source wins; say so in your end report.
4. Read helper output under `.plan/tmp/prework/<task>/` if the kickoff names it.
5. Run the runner's `doctor` line from the kickoff. Apply its printed fix when it is yours to apply; otherwise stop BLOCKED `tooling`. Never start a gate on a failed doctor.

## The loop, in short
- Use the exact runner lines the kickoff prints (`doctor`, `stories --sprint <ID> [--story <Screen.state>]`, `status --sprint <ID>`). Never point `--repo` at another checkout.
- Inner loop: write code, let it reach Studio through the game's sync mode (`game.toml` `studio_sync`, see `docs/STUDIO_SYNC.md`), run `stories` for the screen, read the verdict, fix, repeat. Run the Lune specs you touched first.
- When every screen is green on stories and Lune: commit by explicit path and report DONE. Never run `sprint` or `regression` yourself: the coordinator runs the one full gate on your commit.
- Exit codes: 0 PASS, 1 FAIL, 2 not ready, tooling error or BUSY.
- Details (verdict JSON, red gate, vision round, commits, BLOCKED): `references/fast-lane-loop.md`.

## Helpers
- Helpers are on demand: ask in your report (`helper_requests`); the coordinator creates and delivers them. Never launch helpers through your own task tool.
- A helper draft is a proposal. On a local-primary sprint you write the implementation yourself; stories, fixtures and tests from helpers are fine.

## Rules card (fast lane)
- Scope lock: only the plan's file list; a needed file outside it is a `SCOPE_REQUEST` block, not a stop.
- Server authority: intent only from the client, no optimistic spending.
- Verify every engine API you have not verified this session (`rbx-docs-search` or roblox-docs).
- List new user-facing strings in your end report.
- Hard safety limits: no purchases, uploads, credentials or account actions; no history rewrites.
- Commit by explicit path; no force, rebase or amend; tests before commit.
- Studio MCP is for knowledge and tests only; no script or UI writes in Studio.
- Assets: only approved assets, through the game's asset id module.

End report (short): sprint id, HEAD, last verdict path and result, vision status, new user-facing strings, follow-ups, skills used.

## References
- `references/fast-lane-loop.md` - the runner loop, reading the verdict, red gates, vision approval, committing, stopping BLOCKED.
- `references/verification-ladder.md` - which checks to climb before the gate.
- Studio MCP safety: `roblox-runtime-gate`'s `studio-mcp-safety` reference.
- `references/THIRD_PARTY_NOTICES.md` - licences of the adapted text.
