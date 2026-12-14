# {{GAME_NAME}} OpenCode adapter

`docs/rules/SESSION_CORE.md` is the session contract for every session, whatever the coding client; `docs/rules/GAME_RULES.md` adds the game's own rules; `AGENT_RULES.md` is the reference, read by section. This file only points OpenCode sessions at the shared rules; it never overrides them.

- Skill routing is the same as for Kilo: `.kilo/rules/roblox-development-skills.md`. Load a skill at the start of the work it covers; list only loaded ones in a `Skills used:` line.
- Agents, helpers and tool limits are the same as in `.kilo/rules/game-adapter.md`: the coordinator chooses the persona and the MCP servers; sessions never push, tag, switch servers or launch helpers themselves.
- Fast-lane tasks follow `roblox-fast-lane` and `docs/rules/FAST_LANE_RULES.md`.
- Checkpoint: `.plan/tmp/kilo_checkpoint.txt` when the coordinator writes one (SESSION_CORE §7); if it is missing, note "KILO-CHECKPOINT pending (coordinator audit)" and continue.
- Studio sync follows `docs/STUDIO_SYNC.md`; code reaches Studio only through it.
