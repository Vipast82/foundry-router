# Coordinator guide — how a sprint runs in this repo

For the Foundry coordinator and every sprint session. **What to run next:** `docs/MASTER_ORDER.md`. **Exact commands:** `docs/PIPELINE_RUNBOOK.md`. **Session rules:** `docs/rules/SESSION_CORE.md` (loaded by every session); reference: `AGENT_RULES.md` (§1a coordinator, §21 boot gate, §24 safety, §30 tiers). **How code reaches Studio:** `docs/STUDIO_SYNC.md`. The game's identity (ids, env prefix, sync mode, ports) is in `game.toml`.

## 1. Start-of-day checks

| Check | Command / place | Expect |
|---|---|---|
| The branch is current | `git fetch origin` then `git rev-parse HEAD origin/<branch>` | equal (AGENT_RULES §1a) |
| Main checkout is clean | `git status --short` | empty, or only the owner's known files |
| Packages | `Packages/` exists | if missing: `wally install` in the checkout |
| Studio sync ready | the mode in `game.toml` `studio_sync` (`docs/STUDIO_SYNC.md`) | rojo: one serve, plugin connected; mcp_push: doctor's push check green; manual: nothing to check |
| Locks free | `python tools/coord/lock.py show studio` and `… show integration` | `ABSENT`, or a holder you know is active |
| Studio open on TEST | `game.GameId` equals `game.toml` `[ids] test_universe` | never the LIVE universe |
| Boot gate | `GateRunner.boot()` in the server and client VMs | counts equal `GateRunner.expectedBoot` (the only source; never restate them), 0 errors |
| Owner queue | `docs/MASTER_ORDER.md` and the Inbox | any decision the next sprint needs is answered |

## 2. Branches

- The project's branch is the branch of record and the only branch the coordinator uses. Sessions commit `<ID>: …` straight onto it in the main checkout (or onto `track/<name>` in a track worktree, §3). **Sessions never push, in any phase:** the coordinator pushes after closeout verification and checks the remote branch equals HEAD.
- Commit messages start with the sprint id: `<ID>: …`. `prep:` / `handoff:` / `Merge …` messages skip the scope check, so use them only for housekeeping.
- Never rebase or force-push the branch. Never use bare `git stash` / `git stash pop` (the stash stack is shared between worktrees); use a WIP commit.

## 3. Tracks and manual lanes

- **Tracks (the coordinator's):** the coordinator creates `.tracks/<name>` worktrees on `track/<name>`, cut from the branch, runs Studio-free sprints there, and merges them itself, running the Studio gate on the merge result in the main checkout. A track session works only in its worktree: no Studio, Studio sync, gate Studio half or locks, never the main checkout, and `done_check.py <ID> --skip-rows GATE,BOOT,EVIDENCE`. Sessions never create worktrees or branches, never merge and never push.
- **Manual lanes:** a human-driven lane beside the coordinator may work in its own worktree on `sprint/<ID>` (`git worktree add …`, `wally install`, `git config core.hooksPath tools/hooks`), **but its work must be merged into the branch (§4) before the coordinator is asked to touch that sprint.** Studio never syncs from a worktree.

## 4. Merging a manual lane

1. In the sprint worktree: `git merge <branch>`. Fix any conflicts there. The usual conflicts are the append-only tails of STATE.md and the memory files: keep both sides' rows.
2. Run the proof in the worktree: Lune, negative control, and the asset self-tests if the sprint touched assets.
3. Take the locks, **each in its own call**, in this order:
   - `python tools/coord/lock.py acquire studio <ID> "merge"` — needed if the merge touches `src/`, `tests/`, `default.project.json`, `assets/roblox/` or packages, because Studio syncs from the main checkout;
   - then `python tools/coord/lock.py acquire integration <ID> "merge"`.
4. In the main checkout: `git merge --no-ff sprint/<ID> -m "<ID>: merge"`. Merges run no pre-commit hook.
5. Release integration.lock, then studio.lock.
<!-- kit:rojo-only:begin -->
6. If `default.project.json` changed, restart Rojo (§6) and check that the plugin reconnected.
<!-- kit:rojo-only:end -->
7. The coordinator pushes.

## 5. Locks and lanes

- **Lock files:** `studio.lock` and `integration.lock` in `<scratch root>/<project id>` (override: `<ENV_PREFIX>_LOCK_DIR` or `GAME_LOCK_DIR`).
  - Format: one line, `<owner> <ISO time> <SPRINT> <what> pid=<n>`. Absent = free.
  - Helper: `tools/coord/lock.py` (`acquire` / `release` / `renew` / `show` / `break-stale`; acquire exits 3 when busy and never deletes another owner's lock). A lock older than `--stale-min` (default 30) whose `pid=` process is gone shows as `STALE`; only `break-stale` removes it, and only while it is STALE. Sessions acquire with `--wait-min 5` and always pass `--owner <session id>`; they never write a lock file by hand. Track sessions take no locks.
- **Read or take studio.lock in its own tool call, never batched with a Studio action.** A batched check once let a playtest run under another lane's lock.
- **Lane rules:** one Studio holder; merges that touch the synced tree need studio.lock; batch test-mount changes; hold integration.lock only for the merge; at most 2 code lanes, and sprints that touch the same hotspot files merge one after another; verify on the merged HEAD only; owner actions are batched (at most one batch a day); one sprint per session.
- **Hotspot files** that make two code sprints serial: `src/shared/Net/Remotes.lua`, `tests/RegressionIndex.lua`, `tests/GateData.lua` (`MOUNTED_TESTS`, `EXPECTED_BOOT`), `default.project.json`, `docs/progress/STATE.md`.

<!-- kit:rojo-only:begin -->
## 6. Rojo

- **One serve**, on the port in `game.toml` `[ports] rojo` ({{ROJO_PORT}}), root = the main checkout.
- **Restart it only when** `default.project.json` changed, the serve died, or there are duplicates (AGENT_RULES §27):
  1. Stop every `rojo` process.
  2. Start `rojo serve` hidden from the main checkout root.
  3. If the Studio plugin has not reconnected within 60 s, the session reports BLOCKED `tooling` and the Foundry Client's Studio auto-reopen (TEST place only) reopens the place so Rojo reconnects. **Plugins → Rojo → Connect** is an owner click only when auto-reopen is off.
- Never serve a worktree, and never run two serves.
<!-- kit:rojo-only:end -->

## 7. Studio MCP servers

| Server | Use it for | Notes |
|---|---|---|
| Official Studio MCP | `execute_luau` in the Edit DM (check files, inspection), `start_stop_play`, `screen_capture`, `skill`, `http_get`, `search_asset` (Roblox-authored audio only) | `start_stop_play` can hang; prefer robloxstudio-mcp playtests |
| `robloxstudio-mcp` (pinned version, the same in Foundry, the coding client and the Studio plugin) | `solo_playtest` / `multiplayer_playtest`, `eval_server_runtime` / `eval_client_runtime` (boot gate, GateRunner CALLs), `get_runtime_logs`, profilers, device simulator, `export_rbxm` | the plugin and server versions must match; a server started with `--auto-install-plugin` overwrites the plugin with its version |
| Open Cloud | `tools/assets/roblox_cloud.py` only | the key reaches nothing else |
| `Media_Gen` (when the game uses it) | audio; 2D images only after the owner's decision | always `library: "game"`; one `media_check_job` per job, never a polling loop |

Never: `upload_image` / `insert_asset` for production content, any test on the LIVE universe, raw data-store or Luau-execution calls outside TEST.

## 8. Gates and done

- **Tiers:** A = server, shared or gameplay code; B = client-only UI or visual code; C = docs or assets with no `src/` or `tests/` change (AGENT_RULES §30).
- **Studio check:** `tests/checks/<ID>_check.lua` (PASS/FAIL lines plus a negative control) with its own list of the PASS lines it prints (`M.EXPECTS`), a `tests/RegressionIndex.lua` row whose `expectPass` is the length of that list, and `GateRunner.run(...)`.
- **Gate:** two runners, one set of verdict lines (`GATE <ID> PASS|FAIL`): non-fast-lane sprints use `tools/gate.ps1 … -Finish -StudioFile …`; fast-lane sprints use Foundry's `studio_gate`, run by the coordinator. Track sprints run no gate; the coordinator gates the merge. The CALL list comes from `tests/RegressionIndex.lua` (`-Regression none | subset:<name> | full | <id,id>`); `<ID>_gate_verdicts.json` is stamped with the full HEAD and a verdict file from another HEAD FAILs; `-Finish` refuses a tier A/B run without `-StudioFile` or without both boot-gate PASS lines; a row whose `expectPass` is still `nil` cannot be selected (run it unpinned once; when it printed every line of its `EXPECTS` list, pin the length of the list). Run it as `pwsh -NoProfile -File tools/gate.ps1 …`, without `-ExecutionPolicy Bypass`. Its host half runs the full Lune suite, so run it in the background under `tools/guard/run.py`. While working, sessions run only the specs for the modules they touched; the coordinator re-runs the full suite and carries a PASS by content hash.
- The gate reads devices, the run-last suites and the evidence folder from `game.toml` `[gate]`.
- **When a Studio check fails:**
  1. **Small fix in the sprint's own files:** fix it in the same sprint, re-run Lune, re-run the failing leg **and** the full check, then gate. Log each failure and fix in the evidence log as `FIX: <leg> <cause> -> <change>`.
  2. **The test is wrong, not the game** (stale expectation, test setup, hard-coded counts): fix the test in the same sprint and say so in the summary; never weaken a check to make it pass — the negative control must still FAIL.
  3. **Anything bigger, a fix in another sprint's files, or a design question:** stop that leg. The session records the failure as a `MEMORY_NOTE` (file `KNOWN_ISSUES.md`) and in the summary as NOT DONE, and files a `SCOPE_REQUEST` for any file outside its plan; the coordinator (or the owner) opens a **`fix/<ID>` sprint** and queues it before the next step in the same chain. A design question is BLOCKED `product` with 2–4 options.
  4. **Two failed fix attempts on the same leg** count as "bigger" (rule 3).
  5. A fix that changes another already-verified sprint's behaviour re-runs that sprint's regression row before the gate.
- **Done:** `python tools/guard/done_check.py <ID>` → `DONE-CHECK <ID> PASS`.
- **Closeout records:** summary (status word), STATE ledger row (≤ 600 chars), `MEMORY_NOTE` lines for decisions and known issues (the coordinator writes them to `docs/memory/`), and the sprint's status in `docs/MASTER_ORDER.md` if the plan lists it.

## 9. Owner actions (batched, at most one batch a day)

Sessions report an owner action as BLOCKED, `blocker_kind: user_action` (what, why, exact clicks, expected end state); the coordinator batches them and starts a fresh session after. Typical owner-only steps: Creator Hub settings, badge creation, game icon and thumbnails, going live, prices and on-sale, signing Studio in, approving visuals and the first queue.

## 10. Where the records live

| What | File |
|---|---|
| Order and status of every sprint | `docs/MASTER_ORDER.md` |
| Sprint specs | `docs/SPRINTS.md` (or `docs/SPRINTS_<TRACK>.md`) |
| Plans, summaries, evidence logs | `docs/progress/<ID>_*` |
| Sprint ledger | `docs/progress/STATE.md` |
| Project memory: decisions, conventions + API surface, known issues, assets | `docs/memory/` (`DECISIONS.md`, `CONVENTIONS.md`, `KNOWN_ISSUES.md`, `ASSETS.md`, `sprints/`, `tracks/`), written by the coordinator from `MEMORY_NOTE` lines |
| Committed screenshots and reports | `game.toml` `[gate] evidence_folder` (default `docs/evidence/<task>`) |
