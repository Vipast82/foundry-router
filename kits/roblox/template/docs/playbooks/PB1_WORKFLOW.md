# PB1 — How to run a sprint fast and right

The coordinator assigns the model per sprint. Work happens in your workspace: the main checkout on the project's branch, or a coordinator track worktree `.tracks/<name>` (no Studio there).

## 1. The loop that works
1. **Plan in a file, not in your head.** The coordinator's plan `docs/progress/<ID>_PLAN.md` exists (or `python tools/guard/plan_new.py <ID>` scaffolds one): read it and do its STEP 0 re-verify. Never create or widen its `Files this sprint may change` list (the commit hook enforces it); a missing file is a `SCOPE_REQUEST`. Tick the checkboxes as you go: the plan is your memory in a fresh session.
2. **Read narrowly.** Windows of ≤ 80 lines (`python tools/guard/outline.py <file> --range a:b` or `--grep`). Read the sprint block + its `Read first:` list + the playbook section. Do not open whole 300+ line services; grep for the function you need, read 40 lines around it.
3. **Look it up, then write (§27).** For every Roblox API, service or UI behaviour you are about to use and have not verified this session: one Studio `skill` or `http_get` call (or a Roblox docs MCP), and a one-line note of the topic or page in the plan file. Cheap, and it beats memory every time.
4. **Skeleton first, then fill.** Create every new file from its template (PB2, `templates/`) with all functions stubbed and `-- TODO(<ID>)` bodies. Run `stylua` + `selene` on the skeleton. Then fill one function at a time and re-run lint after each.
5. **Write the test before the feature body.** Copy `templates/check_template.lua`, write one check per acceptance line with the assertion you expect, run it (all FAIL), then implement until PASS. This is also your negative control (§8).
6. **Small edits only.** AGENT_RULES §34 limits (unique anchors, one hunk ≤ 60 lines, new files over ~300 lines in parts). Re-read the lines you changed (§7).
7. **One verified item at a time** → append raw output to `docs/progress/<ID>_EVIDENCE_RAW.log` → tick the plan → next.
8. **Stop at the first surprise.** If reality differs from the spec (missing function, different signature), write it in the plan file under *Deviations* and look it up in `docs/memory/CONVENTIONS.md` ("API surface: <area>") before guessing.

## 2. Tool calls that save time
- **Exact paths:** paths are relative to your workspace (§6); absolute executables. Lint: `stylua <file>` then `selene <file>`.
- **Studio:** run server checks in a **fresh Server VM** (`start_stop_play` → `eval_server_runtime`) whenever a check `require`s a service (the Edit-VM `require` cache is stale after a sync). Pure config or data checks may use the Edit VM.
- **Client assertions:** the MCP eval bridge does not receive remotes reliably — assert through the production module's mirror state or test seams, not by connecting `OnClientEvent` in the eval thread.
- **Git:** raw `git` only. `git add <paths>` explicitly; then `git show --stat HEAD` + `git status --porcelain`; `git diff --stat` must equal `git diff --stat --ignore-cr-at-eol` (CRLF trap).
- **Captures:** `pwsh -NoProfile -File tools/capture-window.ps1 -Process RobloxStudio -Evidence -Out <evidence folder>` — never take focus; INVALID(occluded) ⇒ wait 30 s, retry once.
- **Gate:** `pwsh -NoProfile -File tools/gate.ps1 -Sprint <ID> -Files <paths> -Suites <ids> -Regression subset:<name> -Tier <A|B|C>` → make the MCP calls it prints → `… -Finish -StudioFile docs/progress/<ID>_studio_lines.txt` (`-Files` is mandatory). It does the committed-code hashes, boot gate, suites, regression and the negative-control check and writes the raw log.
- **UI:** run `tests/lib/UiLayoutCheck.lua` on the panel at the device sizes in `game.toml` `[gate] devices`; fix until PASS; only then take the one capture set.
- **Rules:** `docs/rules/SESSION_CORE.md` is the core (always loaded); read `AGENT_RULES.md` sections only when its trigger table says so.

## 3. Definition of done (copy into the plan file; drop the lines your tier skips — AGENT_RULES §30)
- [ ] Tier written in the plan (A / B / C) and matches the files changed.
- [ ] Every deliverable exists and is lint-clean (`stylua --check`, `selene` 0 errors).
- [ ] Boot gate captured first (services / modules / 0 errors, against `GateRunner.expectedBoot`).
- [ ] Acceptance suite all PASS on the committed code (hashes), **twice** if it touches profile data.
- [ ] Negative control printed a FAIL once.
- [ ] Regression subset named in the spec is green (`tests/RegressionIndex.lua` subsets).
- [ ] Tier C only: `git diff --stat -- src tests` quoted empty; checklist + numbers + contact or listening sheet in the log.
- [ ] UI or visual: capture set + one-line OBSERVATION per image; status at most COMPLETE-PENDING-VISUAL-REVIEW.
- [ ] New remotes, strings, config keys and asset ids listed in the summary.
- [ ] Pure modules: `lune run tests/lune/run.luau` PASS (and `-- --negative` PASS) before Studio (§32).
- [ ] Commit by explicit paths (hooks pass — never `--no-verify`); summary from shipped code; STATE.md row ≤ 600 chars + `MEMORY_NOTE` lines for new API, decisions and known issues.

## 4. Traps already hit elsewhere (and the fix)
| Trap | Fix |
|---|---|
| Summary written from the plan, not the code | Write the summary last, with the committed source open; quote signatures from the file. |
| Test passed in the Edit VM, failed in play | Fresh Server VM for anything touching `self.Services`. |
| Server send log used as "replicates" proof | Only a client-side assertion counts (§8). |
| Profile-mutating test passes once | Snapshot → fixture → restore with an FNV hash (`templates/check_template.lua`). |
| Hard-coded number crept into a service | Put it in `src/shared/Config/<X>.lua` with `-- TODO(design)` if undecided. |
| Second Heartbeat / `while true` loop | Use `Update(dt)` (ServiceLoader owns the only Heartbeat). |
| `Instance.new("RemoteEvent")` | Add one string to `Remotes.lua`; use `Net.Event(name)`. |
| CRLF churn in a commit | Edit only intended lines; compare `--ignore-cr-at-eol`. |
| Window moved or focus stolen during capture | Only `capture-window.ps1` defaults; never SetWindowPos without 0x0013. |
| Long Studio session re-instantiates client scripts | Use a fresh play session for long client flows. |
| A script patched directly in Studio | Never `multi_edit` / Assistant / subagent edits in the place; change `src/`, commit, let the sync copy it (§27, `docs/STUDIO_SYNC.md`). |
| API guessed from memory | `skill` or `http_get` first; note the page in the plan (§27). |

## 5. Owner actions (only when unavoidable)
After all independent work, report BLOCKED, `blocker_kind: user_action` (AGENT_RULES §10). Batch everything into that one report: Creator Hub steps, badge creation, a second account for invites, each with the exact click path and the expected end state. Nobody pastes anything back: the coordinator starts a fresh session after the owner acts.
