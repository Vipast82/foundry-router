# Fast-lane rules card

For a task in the coordinator's `[fast_lane]` profile, this card, the `roblox-fast-lane` skill and the one-page plan replace the full AGENT_RULES ceremony. `docs/rules/SESSION_CORE.md` still applies (report block, stops, never push), and anything this card doesn't mention defaults to it and `AGENT_RULES.md`. The game's own rules (`docs/rules/GAME_RULES.md`) apply in the fast lane too.

## Keep
- **Scope lock (§3):** only the plan's "Files this sprint may change"; no new packages or folders the plan doesn't name. The commit hook enforces it. A needed file outside the list is a `SCOPE_REQUEST`: keep working on the rest, never edit it.
- **Server authority (§5):** the client sends intent only; no optimistic spending, no local grant, no success shown before the server's reply.
- **Verify Roblox APIs (§4, §27):** `rbx-docs-search` or a Roblox docs MCP before any engine API you haven't verified this session.
- **Content safety (§12):** list new user-facing strings in the end report.
- **Hard safety limits (§24):** no purchases, uploads, credentials or account actions; no history rewrites; never push (the coordinator pushes).
- **Tests before commits (§8):** Lune specs and the sprint's stories pass before a commit.
- **Commits (§9 step 1, §18):** explicit paths, message `<ID>: …`; no force, rebase, amend or `--no-verify`; check the commit landed.
- **Style (§11):** StyLua and Selene clean (the hook checks).
- **Studio MCP is knowledge and tests only (§27):** code lives in `src/` and reaches Studio through the game's Studio sync (`docs/STUDIO_SYNC.md`); no script or UI writes in Studio, by Assistant or by `execute_luau`.
- **Registered assets only:** use the asset ids the game has already registered; never invent or upload an asset in a fast-lane task.
- **Close-out (§9):** summary and STATE row still happen, in the short close session the coordinator starts after a green gate and vision approval (or its closeout template); the coordinator pushes afterwards.

## Dropped for the fast lane (the runner or the coordinator covers them)
Raw-evidence formatting (§13), boot-line pasting (§21, the runner reads boot gates), status-word ceremony (§9), evidence tiers (§30), per-step plan ticking (§34).

## Done
The coordinator runs `studio_gate`; it prints `GATE <ID> PASS` and the coordinator records the vision approval at that revision (one vision round). Red gates and vision findings are fixed in the same session, re-running only the affected stories and specs; never run the full gate yourself. Close-out check: `done_check.py <ID> --skip-rows GATE,BOOT,EVIDENCE`. Stops use the coordinator's report (BLOCKED + `blocker_kind`); nobody answers questions mid-session.

## End report (short)
Sprint id, HEAD, last verdict path and result, vision status, new user-facing strings, follow-ups, `Skills used:`.
