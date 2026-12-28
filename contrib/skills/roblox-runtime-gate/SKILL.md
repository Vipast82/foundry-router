---
name: roblox-runtime-gate
description: Validate a Roblox game sprint on the Foundry kit - Lune specs, fresh Studio runtimes, live-to-HEAD hashes, negative controls and raw evidence through tools/gate.ps1 and tests/GateRunner.lua. Load before acceptance or closeout of a main-checkout sprint outside the fast lane.
---

# Runtime gate (kit games)

## When this applies
- **Fast-lane tasks** (`[fast_lane]` profile): do not use this skill. The coordinator runs the `studio_gate` runner; see `roblox-fast-lane`.
- **Track sprints** (a `.tracks/<name>` workspace): no Studio there. Run Lune and the Studio-free checks only, then `python tools/guard/done_check.py <ID> --skip-rows GATE,BOOT,EVIDENCE`. The coordinator gates the merge.
- **Main-checkout sprints outside the fast lane:** everything below.

## The game's own facts
- `game.toml`: env prefix, TEST universe and place ids, gate devices, run-last suites, evidence folder, Studio sync mode. Never hardcode them.
- `docs/rules/GAME_RULES.md`: the game's own rules on top of `AGENT_RULES.md`. They win where they are stricter.
- `docs/STUDIO_SYNC.md`: how code reaches Studio in this game (rojo, mcp_push or manual).

## Steps
1. Read the testing, evidence, boot and Studio sections of `AGENT_RULES.md` and the sprint's test recipe.
2. Run the Lune specs for every module you touched before Studio: `lune run tests/lune/run.luau -- <name part>`. Run the negative control too: `lune run tests/lune/run.luau -- --negative`.
3. Run `pwsh -NoProfile -File tools/gate.ps1` (never `-ExecutionPolicy Bypass`) and execute the calls it prints. Do not recreate its logic.
4. Only the primary agent controls Studio. Take the Studio lock first: `python tools/coord/lock.py acquire studio <ID> "<what>" --owner <session id>`, and release it right after.
5. Boot readings come from the running server and client VMs (`eval_server_runtime` / `eval_client_runtime`), never from an `execute_luau` peer with its own `require` cache. Expected counts come only from `GateRunner.expectedBoot` (data in `tests/GateData.lua`).
6. Assert replication on a client, not only on the server.
7. Record the exact command and raw output, real-Instance evidence, negative controls, hashes of committed code, and a reversible restore of every fixture.
8. Run `python tools/guard/done_check.py <ID>` after the closeout commit. A passing checker is a floor, never proof of visual approval.

## Never
- Weaken an expectation, raise a timeout or drop an assertion to get PASS.
- Edit scripts or UI directly in Studio. Code lives in `src/` and reaches Studio through the game's sync mode.
- Rerun checks that passed: a repair round reruns only the affected checks.

## References
- `references/studio-mcp-safety.md` - read before the first Studio MCP call of a session: pre-flight, live player data, tool quirks, hard stops.
- `references/THIRD_PARTY_NOTICES.md` - licences of the adapted text.
