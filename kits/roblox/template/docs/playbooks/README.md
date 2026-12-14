# Playbooks — help for every sprint

**For the sprint session** (the coordinator assigns the model per sprint). Session rules: `docs/rules/SESSION_CORE.md`. These pages are *accelerators*, not specs: the sprint block and its plan are still the contract (AGENT_RULES §1–§3). Use a playbook to avoid re-deriving patterns, to start from a correct skeleton, and to dodge failures other projects have already paid for.

**How to use (keeps context small):** read `PB1_WORKFLOW.md` once per session, then **only the section of the playbook your sprint needs**. Copy a template from `templates/`, fill it, run the checks. Never paste a whole playbook into a file.

| Sprint kind | Read |
|---|---|
| every sprint | `PB1_WORKFLOW.md` (method, checklists, known traps, tiers, gate) |
| every sprint: stuck, loops, re-reads, edits, terminal, context, closeout | `PB9_GUARDRAILS.md` (`tools/guard`; AGENT_RULES §34) |
| any pure module (Config, Util) | `tests/lune/run.luau` header + `tests/lune/specs/SampleService.spec.luau` as the template (AGENT_RULES §32) |
| any Luau code | `PB2_LUAU_PATTERNS.md` (service, controller, config, remote, join snapshot, per-match reset, tests) |
| putting assets into the game (models, animations, faces, sounds, VFX) | `PB5_ROBLOX_ASSETS.md` |
<!-- kit:assets:begin -->
| making 2D images or audio | `PB3_2D_AUDIO.md` and `docs/ASSET_PIPELINE.md` |
| building a 3D model in Blender | `PB4_BLENDER.md` and `docs/ASSET_PIPELINE.md` |
<!-- kit:assets:end -->

The game may add its own playbooks (PB10 and up) and list them here.

**Templates (`templates/`):** `check_template.lua` (two-sided acceptance test with fixture + hash), `evidence_log_header.md`, `sprint_kickoff.md` (manual runs only), `asset_checklist.md`, `asset_prompt.txt`, `AssetIds_template.lua`, `listening_sheet.html`.

**Precedence:** AGENT_RULES.md and `docs/rules/GAME_RULES.md` > the sprint block > ARCHITECTURE.md > these playbooks. If a playbook snippet disagrees with Roblox's documentation, **the docs win** (§4) — and note it in the summary so the playbook gets fixed.
