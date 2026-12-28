# {{GAME_NAME}} Kilo adapter

`docs/rules/SESSION_CORE.md` is the session contract (Kilo loads it for every session); `docs/rules/GAME_RULES.md` adds the game's own rules; `AGENT_RULES.md` is the reference, read by section. This file adds only Kilo-specific routing; it never overrides SESSION_CORE, and skills never override either.

## Agents and helpers
- The coordinator chooses each session's persona; sessions never pick providers or models.
- A coding session may delegate only to the read-only `explore` agent (its answer is a lead, not evidence). Planner, vision, review, research and helper agents (named with the project's agent prefix, for example `<prefix>-planner`, `<prefix>-review`) are the coordinator's: ask for help through the report's `helper_requests` when the kickoff offers it. Never launch helpers through the task tool.
- Helpers return findings or proposed patches only; they cannot run a shell, control Studio, edit, commit, push, delegate, mark a sprint DONE or approve visuals.

## Skills
- Routing: `.kilo/rules/roblox-development-skills.md`. Load a skill with the skill tool at the start of the work it covers; list only loaded ones in a `Skills used:` line.
- Fast-lane tasks (the coordinator's `[fast_lane]` profile) follow `roblox-fast-lane` and `docs/rules/FAST_LANE_RULES.md`. Kilo's external-skill discovery is off.

## Tools in a Kilo session
- MCP servers are set by the coordinator from the plan's `## Needs`; never switch servers, profiles or `kilo.jsonc`.
- No `question` tool, no web tools; `git push*` and `git tag*` are denied.
- Checkpoint: `.plan/tmp/kilo_checkpoint.txt` (SESSION_CORE §7); never call the Kilo server yourself. `python tools/guard/checkpoint.py` only prints that file's verdict and the context zone.
- Guard tools (`outline.py`, `run.py`, `eol.py`, `plan_new.py`, `done_check.py`) are in `tools/guard/`; call them with `python` (on Windows it may be `py -3`) from your workspace.
- Studio sync follows `docs/STUDIO_SYNC.md`; code reaches Studio only through it.
