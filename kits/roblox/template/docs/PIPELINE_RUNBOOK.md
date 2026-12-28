# Pipeline runbook — how work gets from a tool into the game

The exact commands for every kind of sprint. **Order:** `docs/MASTER_ORDER.md`. **Process rules** (branches, locks, gates, owner actions): `docs/COORDINATOR_GUIDE.md`. **Studio sync:** `docs/STUDIO_SYNC.md`.

## 0. Conventions

- **Repo:** your workspace — the main checkout, or a coordinator track worktree `.tracks/<name>` on `track/<name>` (no Studio, sync or lock steps there). Relative paths below are relative to your workspace.
- **Tool paths:**
  - Rokit tools (`lune`, `selene`, `stylua`, `wally`, and `rojo` when pinned): the user's `.rokit/bin` folder.
  - Python 3.11 or later (the tools read `game.toml` with `tomllib`). On Windows, `python` may be `py -3`.
  - PowerShell 7 (`pwsh`) for `tools/gate.ps1` and the capture tools.
- **Windows console:** set `PYTHONIOENCODING=utf-8` for tools that print `≤` or `—`.
- **Roblox ids** come from `game.toml` `[ids]`:
  - **TEST** universe `test_universe` (place `test_place`) — the only place for tests.
  - **LIVE** universe `live_universe` (place `live_place`) — never used for tests.
- **Env names:** a tool setting `X` is read from `<ENV_PREFIX>_X` (the prefix is `game.toml` `env_prefix`), then `GAME_X`. Foundry sets both.

---

## 1. Code sprints

1. **Plan.** Use `docs/progress/<ID>_PLAN.md`. If there is none, `python tools/guard/plan_new.py <ID>` makes one.
   - It needs a `**Tier:** A|B|C` line.
   - It needs `## Files this sprint may change` with `` - `path` `` bullets, one path per bullet.
   - It needs `## Steps` with checkboxes.
   - STEP 0 re-verifies the facts and logs `DRIFT:` lines.
2. **Hooks.** Set them once per clone with `git config core.hooksPath tools/hooks`; worktrees inherit it.
   - pre-commit blocks scratch files, blobs over 25 MB, secrets, EOL flips, and stylua/selene failures.
   - commit-msg needs `<ID>: …` and every staged path inside the plan's list.
   - **`git merge` runs no pre-commit check** — run the proof commands by hand after every merge.
3. **Lune.** `lune run tests/lune/run.luau [-- <filter>]` and `-- --negative`. While working, run only the specs for the modules you touched (`-- <Name>`); a full run goes in the background under `tools/guard/run.py`, and the coordinator re-runs the full suite itself (PASS carried by content hash). Options: `--serial`, `--full` (ignore the results cache), `--quiet`, `--bail`; env `<ENV_PREFIX>_LUNE_WORKERS` sets the worker count.
4. **Studio check.**
   - Write `tests/checks/<ID>_check.lua` with `PASS:`/`FAIL:` lines and a negative control (start from `docs/playbooks/templates/check_template.lua`), and add its row to `tests/RegressionIndex.lua` (`file = "checks/<ID>_check"`). The `tests/checks/` folder is already mounted, so no `default.project.json` edit is needed.
   - Run `require(game.ServerScriptService.GateRunner).run("<id>|subset:x|full")`, then `GateRunner.tally(…)`.
   - VMs: server → `robloxstudio-mcp eval_server_runtime`; client → `eval_client_runtime`; edit → official Studio MCP `execute_luau`.
   - **Boot gate:** counts equal `GateRunner.expectedBoot`, 0 errors. A check reads `GateRunner.expectedBoot` or the loaders' attributes, never a hard-coded count.
5. **Gate.**
   - `pwsh -NoProfile -File tools/gate.ps1 -Sprint <ID> -Files <a,b> [-Regression subset:x|full] -Tier <T>` (no `-ExecutionPolicy Bypass`). The host half runs the full Lune suite and the negative control, so run it in the background; a failed earlier step skips both Lune steps.
   - Make the Studio calls and write the lines to `docs/progress/<ID>_studio_lines.txt`.
   - **Edit-DM require cache:** the edit DM may still hold a `GateRunner` required earlier, so a new check file is not seen. Require a fresh clone instead: `local c = game.ServerScriptService.GateRunner:Clone(); c.Name = "GateRunner_fresh"; c.Parent = game.ServerScriptService; local r = require(c).verifyLive({...}); c:Destroy()`. The same applies to any mounted check module required before a change.
   - Then run `… -Finish -StudioFile docs/progress/<ID>_studio_lines.txt` → `GATE <ID> PASS`.
   - Foundry's `studio_gate` is the fast-lane gate, run by the coordinator. It reports the same verdict lines; it is never a second source of truth for a sprint's gate.
   - **A check fails?** Follow COORDINATOR_GUIDE §8.
6. **Close.**
   - Write the summary (`docs/progress/_SUMMARY_TEMPLATE.md`) and the STATE row.
   - Commit them as `<ID>: closeout` by explicit paths.
   - `python tools/guard/done_check.py <ID>` → `DONE-CHECK <ID> PASS` (track: `--skip-rows GATE,BOOT,EVIDENCE`); paste it in the final report. FAIL → fix, commit, re-run.
   - Sessions never push or merge: the coordinator merges tracks and pushes.

---

## 2. TEST publish and server checks

Sessions do this themselves; the owner is not asked (details: `docs/runbooks/TEST_EXPERIENCE.md`).

- **Publish TEST:** `python tools/assets/roblox_cloud.py publish-test` builds `default.project.json` into a place file and publishes it as the TEST place's live version (`PUBLISHED_TEST version=N`). It refuses any other universe. A Rojo game needs `Packages/` (`wally install` first) and the Rojo CLI. Roblox answers 409 "Server is busy" while the place is open with Team Create; the tool waits and retries.
- **Publish TEST without test code:** `python tools/assets/roblox_cloud.py publish-test --release` builds `release.project.json`, runs `lune run tools/release/check_build.luau` on it and publishes only if the check passes. Allowed lines of the check's require scan: `tools/release/require_allow.json`.
- **A game without the Rojo CLI** (`mcp_push` or `manual`) cannot build a place file from the repo. Save the place from Studio (**File > Save to File**) and pass it: `publish-test --file <place.rbxl>`; add `--release` to run the build check on that file first (`docs/STUDIO_SYNC.md`).
- **Read a published TEST server:** `python tools/assets/roblox_cloud.py luau-test --code-file F.luau` runs the code on a server of the TEST place (Open Cloud Luau execution) and prints its log lines and return values. Record that output as evidence.
- **Key:** Foundry passes the Open Cloud key in `ROBLOX_OPEN_CLOUD_KEY` (secret-store name: `game.toml` `[secrets] open_cloud_key`). Never print it or put it on a command line. The tool's log records method, path and status only.

---

## 3. Uploads and store items

- `python tools/assets/roblox_cloud.py selftest` proves the tool offline.
- One file: `upload --file F --name N --type model|decal|audio|animation (--user-id U | --group-id G) [--description D]` (exactly one creator) → `ASSET name= id= moderation= state=`. Many files: `upload-batch --manifest M.json --user-id U --out ids.json`.
- Polling: `status --operation OP` (one poll) or `asset --id N`. Wait for moderation `Approved` before a Studio check. Stop after 2 rejections.
- Store items: `store-list`, `store-get`, and the owner-only `store-update` / `store-batch` with `--yes-owner-approved`. Robux tests use TEST copies of the items, never LIVE.
- **TEST-only raw access** (`raw --method … --path /…`): data-store, memory-store and Luau-execution paths are allowed only on the TEST universe; DELETE, secrets and inventory are always refused.
- Badges: Creator Hub by hand (owner).

<!-- kit:assets:begin -->
---

## 4. Assets (3D, 2D, audio)

The asset pipeline (Blender builders, FBX export, 2D import, audio post, ledger) is described step by step in `docs/ASSET_PIPELINE.md`. The short version:

- Blender 4.5 LTS, headless: `blender -b --factory-startup -P tools/blender/<tool>.py -- <args>`. Always pass absolute paths to `--out` / `--save`.
- Numbers first: `tools/blender/mesh_report.py` → `MESH_REPORT PASS`. Renders: `tools/blender/render_views.py`. Export: `tools/blender/export_fbx.py` → `EXPORT_FBX PASS` (settings in `tools/blender/fbx_settings.json`).
- Upload through `tools/assets/roblox_cloud.py` (§3), then the standalone Studio check under `studio.lock`, then registration.
- Self-tests: `python tools/assets/selftest_all.py --blender <path>`.
<!-- kit:assets:end -->

---

## 5. Hand-only steps (owner)

| Step | Why |
|---|---|
| Creator Hub settings, badges, game icon and thumbnails | no API |
| Going live, prices, on-sale | owner decision (`--yes-owner-approved`) |
| HTTP Requests on in the TEST place (mcp_push games) | a Studio setting (`docs/STUDIO_SYNC.md`) |
| Studio sign-in, Team Create, a modal dialog | only the owner can click it |
