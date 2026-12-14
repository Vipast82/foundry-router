# Roblox and Luau skill routing

Session rules: `docs/rules/SESSION_CORE.md` (Kilo adapter: `.kilo/rules/game-adapter.md`). This file only routes skills; skills never change scope, acceptance, publishing or ownership. Visual approval is the coordinator's (its vision reviewer or the owner), never a session's.

Before implementing or proposing Luau code, load `roblox-luau` and `roblox-architecture` with the skill tool. A code-bearing review adds `roblox-code-review`.

**Fast-lane tasks** (the coordinator's `[fast_lane]` profile) load at the start: `roblox-luau`, `roblox-architecture`, `roblox-fast-lane`, and `roblox-ui` when they touch `src/client/UI/**`. Add `roblox-networking` when the task changes a remote, `roblox-security` for its review, and `roblox-performance` when the plan has a budget check. Never `roblox-runtime-gate` there: the coordinator's `studio_gate` and visual approval replace it.

Load only the specialized skill the affected behaviour needs:

| Assignment | Skill |
|---|---|
| Remotes, replication, server/client contract | `roblox-networking` |
| Player data, save/load lifecycle, schema | `roblox-data` |
| UI construction, responsive layout | `roblox-ui` |
| Input: keyboard, gamepad, touch, bindings | `roblox-input` |
| Measured CPU, memory, network or UI performance | `roblox-performance` |
| Map look: lighting, atmosphere, terrain, materials, scenery, streaming | `roblox-world-building` |
| Remote, reward or data exploit review | `roblox-security` |
| Acceptance or runtime run outside the fast lane (main checkout) | `roblox-runtime-gate` |
| Tests: Lune specs, Studio checks, negative controls | `roblox-testing` |
| Resuming a sprint in a new session (BUILD → CLOSE) | `roblox-sprint-resume` |
| Fast-lane sprint execution (primary) | `roblox-fast-lane` |
| Studio MCP tools and their traps | `roblox-studio-mcp` |
| Open Cloud uploads, publish, store items | `roblox-open-cloud` |
| A release or publish | `roblox-publish-checklist` |
<!-- kit:assets:begin -->
| A Blender-built 3D asset (build, check, export, upload, register) | `roblox-blender-asset` |
<!-- kit:assets:end -->

Other topics load their `roblox-*` skill directly: `roblox-physics`, `roblox-npc-ai`, `roblox-camera`, `roblox-animation-vfx`, `roblox-audio`, `roblox-localization`, `roblox-text-chat`, `roblox-teleport-matchmaking`, `roblox-game-systems`, `roblox-game-design`, `roblox-monetization`, `roblox-analytics-liveops`, `roblox-tooling`. SESSION_CORE, `docs/rules/GAME_RULES.md` and the sprint plan always win over a skill; read a skill's references on demand, never all of them.

Roblox's built-in skills come from the official Studio MCP `skill` tool (read-only guidance, allowed in tracks too): `rbx-docs-search` before any unverified engine API; `rbx-device-simulator-lua` for sizes, orientation and safe areas; `rbx-unit-test` for wiring checks; `rbx-debug` on a red runtime check; `rbx-perf-profiling` for budgets; `rbx-scene-analysis` when a leak check fails. The Assistant `explore` subagent may answer codebase or live-state questions (a lead, not evidence); its `playtest` subagent is advisory and never evidence.

Helpers (created by the coordinator only) may use the documentation lookups and the Studio `skill` tool; nothing else. The primary session alone integrates proposed patches and runs gates; a patch author is never its own sole reviewer.
