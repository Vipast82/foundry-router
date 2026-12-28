# Verification ladder

Climb only as far as the change needs, and say in the end report which rung you reached and what is still owed. A lower rung never stands in for a higher one the plan requires; the `studio_gate` verdict and vision approval are what close a fast-lane sprint.

1. **Static.** `stylua --check` and `selene` (pinned in `rokit.toml`). In a Rojo game (`game.toml` `studio_sync = "rojo"`) also `rojo build` to a temp path, which proves the project file maps. A skip is not a pass: name skipped checks and why. luau-lsp is not pinned in the kit; do not install it, and do not claim a type-check ran.
2. **Lune specs on pure modules.** Models, reason maps, config and geometry take plain values so `lune run tests/lune/run.luau` can load them. Run the specs for every module you touched before Studio.
3. **Place-file assertions (cheap, no Studio).** A Lune script opens a built place with `@lune/roblox` (`roblox.deserializePlace`) and asserts the tree: a module at the expected path, a story present, no stray LocalScript. Add such a script only where the plan's file list allows it.
4. **Engine tests with Jest Roblox (not in the kit).** The Roblox-maintained packages are `roblox/jest` and `roblox/jest-globals` (Wally). Adding them is a new dependency and needs a plan that names it. Jest loads specs with `loadstring`, so the test place needs `ServerScriptService.LoadStringEnabled = true`: that belongs only in a separate test project file, **never in `default.project.json`** or any place that is published. A run that finds zero tests is a setup failure, not a pass.
5. **`studio_gate` runner.** `stories` in the inner loop; the coordinator then runs the full gate on your committed code. Studio rules: `roblox-runtime-gate`'s `studio-mcp-safety` reference.
6. **Approval.** The coordinator's vision approval on the captures, then the owner's playtest for feel. Say when one is still owed.

---
Portions adapted from m4bwav/roblox-agent (MIT, Copyright (c) 2026 Mark Rogers), https://github.com/m4bwav/roblox-agent (`skills/roblox-agent-checks/SKILL.md`, `skills/roblox-agent-cloud/SKILL.md`), retrieved 2026-10-20. Modified for Foundry's Roblox kit: mapped to the kit's pinned tools and the `studio_gate` runner; the pack's self-updating ("evergreen") steps, Open Cloud execution and publishing are not adopted. Licence text: [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
