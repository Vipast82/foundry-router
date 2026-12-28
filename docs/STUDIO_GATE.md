# Studio gate: one command proves a Roblox sprint

`foundry_coordinator.projects.roblox.studio_gate` (the Roblox kit's runner; UI-T0) runs every
check a UI sprint needs against Roblox Studio and writes one JSON verdict.

**Which game it runs for (v0.181.304).** The runner moved from projects/animaluprising to the
Roblox kit. Its game values come from the game repo's `game.toml` ([game] env_prefix,
project_id, name; [gate] devices, run_last_suites, evidence_folder, picture_format; [ports] push_bridge), then
from the flags `--env-prefix`, `--devices`, `--run-last`, `--evidence-folder` and `--lock-dir`.
Without them it uses the kit's defaults: devices GAME_<W>x<H>, no last suites, evidence in
`docs/evidence/{task}`, the lock in the first of `<PREFIX>_LOCK_DIR` and `GAME_LOCK_DIR` that is
set, else `<source root>/_scratch/<project id>` (source root: `C:/Roblox` on Windows,
`~/.foundry` elsewhere).

**Picture format (v0.181.379).** `picture_format = "webp"` in [gate] saves story captures as lossless
WebP: every pixel is the same as in the PNG, in about half the room. New games start with it; a game
without the line keeps PNG. A suite's own frame has the format of the name it asks for
(`CAPTURE_READY docs/evidence/<ID>/shop.webp`). The WebP file is read back and compared before it
counts. Reviews are sent a PNG made from it, so no model needs to read WebP. Old pictures stay as
they are. To change a running game: add the line, and check that its own tools, tests and plans do
not name `.png` frames; approval rules that name `*.png` take `*.webp` too.

AnimalUprising keeps `py -m foundry_coordinator.projects.animaluprising.studio_gate`: that old
path sets AU's values (AU_* devices, S46 last, `docs/evidence/UI-v3/{task}`, `AU_LOCK_DIR` or
`C:/Roblox/_scratch`), so every AU command below works as before. It
replaces the printed CALL plan that a model used to execute by hand
(`tools/gate.ps1` + `GateRunner.run`, 40–80 MCP calls per gate with pasted
output). No model copies tool output any more; the model reads one verdict.

It is a plain CLI. A Kilo session runs it in its inner loop, and the
coordinator runs it as the verify step of a fast-lane task
(docs/FAST_LANE.md). Plan: `docs/plans/AU_UI_REWORK_PLAN.md` section 6.

## What it does

`sprint` mode, in order:

1. **Host checks** (ported from `tools/gate.ps1`): HEAD, files under test
   committed, no CRLF-only churn, the FNV hash maps (`tools/hash_fnv.ps1`),
   Lune specs and the Lune negative control. Tier `C` also requires no
   `src/`/`tests/` change since the previous commit.
2. **Live hash check:** `GateRunner.verifyLive` in Edit mode confirms Studio
   runs the committed files (synced by Rojo, pushed by the runner, or copied by
   hand: see "Studio sync modes" below).
3. **Stories in Edit mode:** for each story in the sprint's gate file and each
   of the five sizes, switch the device simulator to the `AU_*` device, mount
   the story with `StoryHarness`, run `UiLayoutCheck` on the mounted tree,
   capture a PNG with the community `capture_screenshot`, unmount. The screen
   size and the PNG size must both equal the device size.
4. **Focus walks** on stories (Edit mode, `FocusWalk.walk`).
5. **Playtest lane** (only when the gate file has wiring, touch or panel focus
   checks, or a regression selection applies): one solo playtest for the
   wiring and touch snippets and the in-play focus walks; then the CALL plan
   built with `GateRunner.run` (Edit) runs **one fresh solo playtest per
   suite** (below), then `GateRunner.tally` over the original CALL numbers.
6. **Console check:** any console error line that was not there at the start
   fails the gate.
7. **Verdict:** writes the verdict JSON, appends one evidence block to
   `docs/progress/<ID>_EVIDENCE_RAW.log`, prints `GATE <ID> PASS|FAIL`.

The CALL plan is executed exactly as `GateRunner` prints it:

| CALL line | How the runner executes it |
|---|---|
| `vm=server` | community `eval_server_runtime` |
| `vm=client` | community `eval_client_runtime` |
| `vm=edit` | official `execute_luau`, datamodel Edit |
| `MANUAL (bridge)` in the server VM | reads the suite's file from the commit under test and sends its text inside the call (v0.181.393: no `HttpService` request; Studio 0.751 refused the one a bridge suite made to `127.0.0.1`), loads it into a temporary ModuleScript, `require`s it through community `execute_luau target="server"`. Re-boots `ServiceLoader` first if `HeartbeatConn == nil`, except for `S11_5_boot_check` (never manufacture a boot) and `S20_check` (its runbook runs it on the never-booted eval cache; a re-booted set has no generated map). The source runs as a function body with `print` captured, so a script that only prints its lines, a module that returns its report, and a module that returns a function (called for the report, S44) all work; a crash keeps the lines printed before it and names the error and traceback, and a dependency that fails to load gets its console error attached. Values a runbook hands over on `_G` (S33: `S33_ABILITY_SOURCE` = AbilityService at HEAD) are set right before the `require`. |
| `MANUAL (bridge)` in the Edit VM | the same wrapper through official `execute_luau` (Edit), no re-boot |
| bridge the runner cannot run | `UNKNOWN` with the reason, never sent, never retried: a suite that reads the host filesystem through `io.*` (S00), or needs a host runner on a `127.0.0.1` port that is not listening (S05 `:8431`, S13.6 `:8436`) |
| bridge whose every `FAIL:` line says the session shape is missing | `UNKNOWN` (the raw lines stay in the tally): "Needs a 2-client playtest", "needs a Studio PLAY session", "verified in play session", "needs a live client" |
| `MANUAL (bridge)` in the client VM | not executable: recorded `UNKNOWN` |
| `SKIP offstudio` | recorded as SKIP, never as PASS |
| other `MANUAL` | not executed; no evidence (the tally sees it missing) |
| `DYNARG` | each `<token>` is filled from the most recent earlier output matching `token=value` or `token: value`; an unresolved token is a FAIL line for that CALL |
| `tightBefore` pairs | issued back to back by the script (milliseconds apart) |

**Per-suite fresh playtests.** Every regression suite runs in its own solo
playtest: start, boot CALL 1-2 re-run (both must PASS, else that suite's line
stops), the suite's `setup` steps, its play steps, stop. Bridge suites always
run alone (their `SL:Boot()` re-boot would hijack later suites'
RemoteFunctions). A suite whose run hit only tool errors or timeouts (no
assertion `FAIL:`) is retried once in a fresh playtest; both runs are in the
raw log and a non-required `regression.<suite>.retry` SKIP check records it.
When the CALL plan does not match `tests/RegressionIndex.lua` at HEAD, the
suites run in one shared playtest and `regression.mapping` is UNKNOWN.

**Play viewport.** In every playtest that has a client CALL, after the boot
gate, the runner applies AU's recipe on the play client (`set_device_simulator
target=client-1 deviceId=average_laptop resolution=1920x1080 pixelDensity=96
scalingMode=ActualResolution`), waits 1.2 s and reads
`workspace.CurrentCamera.ViewportSize` back (a `VIEWPORT` line). The Edit-time
device set before the plan does not hold in play (GF-GATE1 2026-10-28 measured
1920x1060). When the read-back is off by more than 2 px the
`regression.viewport.<group>` check is UNKNOWN (tooling) and that group's
client CALLs are UNKNOWN, so a `FAIL: SIZE ...` line is never a product FAIL.

**A step that raised.** When a step's own Luau raises inside a live eval
(`ERROR: <script>:<line>: ...`), the step ran: its CALL is `FAIL: GATE call n
raised` (a FAIL check, no retry), not a tool UNKNOWN.

`tests/RegressionIndex.lua` entry fields the runner reads (all optional):

| Field | Meaning |
|---|---|
| `isolation = "shared"` | opt out of the fresh playtest; consecutive shared suites share one (ignored for bridge suites) |
| `setup = {"server.<expr>", ...}` | steps run after the boot gate, before the suite; each is a `regression.<suite>.setup<k>` check, and a setup FAIL counts as an assertion failure |
| `runLast = true` | the suite runs after every other suite (`S46` always does: it has no teardown and quiesces the match) |
| `rerunAfter = {"S48"}` | the suite runs again, fresh, after `S48` when it first ran before it |
| `waits = {[stepIdx] = seconds}` | sleep before that step (a plain list counts from 1) |

**Fail closed everywhere.** A tool error, timeout or unparsable output is
`UNKNOWN`, and `UNKNOWN` or `SKIP` on a required check keeps the gate red.

## Setup on the workstation

Run once, then `doctor` before every sprint.

**Python.** Run the module from a Foundry-Router checkout (the live
coordinator uses `C:\Users\owner\foundry-deploy`). Standard library only.

**Both MCP servers**, connected to the same Studio at once:

| Server | Command the runner starts | Needs |
|---|---|---|
| Official Studio MCP | `cmd.exe /d /c %LOCALAPPDATA%\Roblox\mcp.bat` | Studio open with its MCP server enabled. Every tool takes `studio_id`; the runner resolves it with `list_roblox_studios`. |
| Community `robloxstudio-mcp` | `cmd.exe /d /c "C:\Program Files\nodejs\npx.cmd" -y @chrrxs/robloxstudio-mcp@3.6.0` | Node.js, the package fetched once with `npx`, and its Studio plugin enabled. |

`FOUNDRY_MCP_OFFICIAL` / `FOUNDRY_MCP_COMMUNITY` override a command with a
JSON argv list (tests, unusual installs).

Every `robloxstudio-mcp` connected to that Studio (the gate's, the game's `kilo.jsonc` /
`opencode.jsonc`, Claude Code's) must be the same version: since 3.4.4 Studio answers mixed
versions with HTTP 426 `plugin_version_mismatch`. The pin is `install/pins.env`
`MCP_VERSION` (`mcp_stdio.COMMUNITY_PACKAGE`); the AU preflight check
`au.mcp.studio_community_version` warns when a config names another. 3.6.0 answers a
playtest start or stop still running after 25 s with `state: "pending"` and a `requestId`;
the runner collects the outcome with `get_request_status` within the same timeout and never
counts a pending reply as done.

**Studio:**
- exactly one Studio open on the AU place, or pass `--place NAME` (a
  substring of the Studio name; the place file may be named after a restore);
- Edit mode (no playtest running) and not minimised;
- `StarterGui.ShowDevelopmentGui = true`;
- Game Settings → Security → Allow HTTP Requests on (the source push of `mcp_push` needs it);
- the five custom devices `AU_1920x1080`, `AU_1366x768`, `AU_1024x768`,
  `AU_844x390`, `AU_390x844` (PixelDensity 96). `doctor` creates missing ones.
- Scene Analysis beta on (File → Beta Features) for the planned leak check.
  `doctor` does not check this yet.

**AU repo (Rojo-mounted):**
- `tests/lib/StoryHarness.lua`, `tests/lib/FocusWalk.lua` and the existing
  `tests/lib/UiLayoutCheck.lua` at `ReplicatedStorage.TestLib`;
- `GateRunner` and `RegressionIndex` in `ServerScriptService`;
- with `studio_sync = "rojo"` (the default): one `rojo serve` on the
  port in `game.toml` `[ports] rojo` (a kit game's `tools/rojo_serve.ps1`; without a
  game.toml, the `servePort` in `default.project.json`, default 34872), with the Studio
  plugin connected. Without Rojo see "Studio sync modes" below;
- Lune on PATH (`rokit install` in the AU repo).

**Captures and display scaling.** The community capture returns the PNG at
exactly the simulated device size, also at 125 % Windows scaling (measured
2026-10-20), so no scaling change is needed. The verdict records the real
capture size and fails a mismatch.

## Studio sync modes

`[roblox] studio_sync` (project settings page, "Roblox game" section; AnimalUprising's old
`[animaluprising] studio_sync` is read as the same key; default `rojo`) says how the code committed at HEAD gets into the workstation's Studio.
Studio slots (containerised Studio, Linux) follow it since v0.181.329 (plan 11 R1): with
`mcp_push` the slot's Rojo stays stopped and the gate in the slot pushes HEAD into the slot's
Studio (`slot-checkout --sync mcp_push`; an older slot image keeps serving Rojo and the gate uses
it). `rojo` and `manual` keep the slot's own Rojo, as before, and so do Windows slots and a lane
whose worktree is on the slot. Hand edits in a slot's Studio are items of that slot (the record
is copied into the slot before its gate and what the slot's push found comes back after it).

| Mode | How HEAD gets into Studio | What proves it |
|---|---|---|
| `rojo` (default) | `rojo serve` + the Studio plugin sync the checkout, as before. | The pre-play verify (`GateRunner.verifyLive` + the Rojo-mount hash read). |
| `mcp_push` | The runner pushes it before every Studio step (below). No Rojo. | The same pre-play verify, unchanged. A push failure stops the gate as tooling. |
| `manual` | The implementer copies the committed file content into the mapped DataModel paths with the community script tools (`set_script_source`, `edit_script_lines` with `expected_revision` + `operation_id`). No Rojo, no push. | The same pre-play verify: a wrong or missing copy is a tooling stop ("Studio copy is stale"), never a pass. |

**`mcp_push`, step by step** (`studio_gate.sync_head`; also by hand:
`py -m foundry_coordinator.projects.animaluprising.studio_gate --repo <AU> push
[--dry-run] [--adopt-clean]`). The runner's mode comes only from `--sync` (the
coordinator passes it outside rojo mode); without it the runner is in rojo mode,
whatever the environment says. `push` itself always pushes:

1. The mounts come from `default.project.json` at HEAD, the files from
   `git ls-tree -r HEAD` under the mounted paths. `Packages/`,
   `ServerPackages/` and `DevPackages/` (wally-installed, never committed) are read from the
   working tree, read-only; each wally package folder is a nested Rojo project
   and its own `default.project.json` decides what is synced, as in Rojo. A
   mounted wally folder that is not installed stops the push (nothing deleted).
2. Classes as Rojo makes them: `*.server.lua(u)` Script, `*.client.lua(u)`
   LocalScript, other `.lua(u)` ModuleScript, `init.*` makes the folder itself
   the script, `.txt` a StringValue. `.json`, `.csv`, `.toml`, `.model.json` and
   models (`.rbxm`/`.rbxmx`) are **not pushed**; the result lists them. A model
   file that is under test stops the gate (models live in the place: change it
   in Studio, or use `rojo` for that sprint).
2b. **Models in the place (v0.181.330, plan 11 R3).** `tests/place_instances.json`
   (`{"instances": [["Workspace", "Map"], "ServerStorage.Enemies"]}`, at most
   500) names the instances the tests need from the place. In `mcp_push` (after
   the push) and `manual`, each Studio step (calls, bots, the gate) checks them
   through the MCP (`FindService`, so a missing service counts as missing):
   `host.place_instances` passes; a missing instance adds a FAIL row and stops the
   gate as tooling, naming them (an environment problem for the owner, not a
   rework). A list that is not JSON, over 500 entries, an entry that is not a path
   of names, or a git failure stops the gate as tooling too. No file, or `rojo`
   (a slot that falls back to Rojo included): no check.
3. One fnv1a32 hash scan of Studio (the gate's `LIVE_HASH` hash, in chunks of
   250 paths) finds what is missing or different; only those are written.
3b. **Hand edits (v0.181.327, D25).** Every write and adopt also sets
   `FoundrySyncHash` (the fnv1a32 of what was written). A tagged script whose
   Studio hash differs from both that and HEAD was edited by hand: it is left
   alone, its Studio source is read (`foundry-sync:read`) and committed with git
   plumbing onto a `studio-edits/<date>-<id>` branch on top of the commit it was
   pushed from (its `FoundrySync` tag, only when that is an ancestor of HEAD; one
   item per such commit, 50 scripts at most; with none, the branch sits on HEAD
   and only discard is offered; the working tree is untouched), and an open item goes
   to `<git common dir>/foundry/studio-edits.json`. The coordinator holds
   sprints whose plan scope names those scripts and raises one Inbox item with
   accept / merge / discard (`studio_edits_answer`). A gate whose sprint changes
   one of them stops as tooling; a discard lets the push overwrite exactly the
   recorded Studio sources once. A tagged script equal to HEAD with no or a stale
   hash is stamped (`foundry-sync:stamp`); one with no hash that differs is
   overwritten as before. An item whose scripts Studio no longer holds at the
   recorded hash is superseded. A hand edit to a script HEAD deleted is kept and
   exported from its commit (or kept and listed when there is none).
3c. **The Studio import (v0.181.328, D24).** A game that lives in Studio first
   (`[roblox] studio_import = true`; the New Roblox game page sets it when "The game
   lives only in Studio" is ticked, `new-game --studio-only` too) starts no sprint until its import has landed; the readiness
   wait names the next step. `studio_gate import` (the owner's workstation,
   their place open in Studio, under the runner lock and `studio.lock`) lists
   every script under the code services (`foundry-sync:list`, nothing in Studio
   changes), reads them (`foundry-sync:read`, each checked against the listing's
   hash), and commits them with git plumbing on an `import/<date>-<id>` branch on
   top of HEAD: files under `src/studio/<Service>/` in Rojo's naming (`.server.luau`,
   `.client.luau`, `.luau`, `init.*` for a script that holds scripts, folders for
   Folders), plus a `$path` and `$ignoreUnknownInstances` per service in
   `default.project.json` (a service already mounted on its own src/studio
   folder, or on a folder with no Luau yet such as the template's src/first, is
   filled in place), and `.foundry/studio-import.json` (every imported script's
   hash). It prints what it did not take (scripts inside a Model, a ScreenGui
   or any non-Folder; disabled scripts and a RunContext other than Legacy; names
   a file cannot carry or longer than 80 characters; names another instance
   beside it, or beside a folder it is in, also has, by case too; names or
   services the project map already uses) and what stays in the place. It
   refuses `--sync rojo`, a `default.project.json` that is not plain JSON, a
   script holding what looks like a credential (the repo's commit hook would
   refuse the landing), and scripts sitting in folders the template's map
   already uses (rename them in Studio, or `--skip-mapped` to leave them).
   Run it in the checkout the coordinator uses. An Inbox item asks the owner to
   approve it (it lands as a Repo change; the kit's pre-commit hook does not
   format or lint `src/studio/` and refuses deleting the hashes file) or
   discard it; a run while one waits, or after one landed, compares instead
   (`import --compare` always): what was added, changed or removed in Studio
   since, against the waiting branch or HEAD. Readiness reads the hashes file
   at HEAD, so any clone knows the import landed. The import tags nothing: the
   first push after it lands adopts the scripts equal to HEAD. A script changed
   in Studio after the import (no tag yet) is kept and asked about like any
   hand edit (its branch sits on the commit that added the hashes file), and
   the push fails closed when HEAD's history holds the landing but lost that
   file (a branch cut before the landing pushes as before). An imported script
   whose file HEAD dropped before its first push is deleted in Studio only when
   it still hashes as at the import (checked again at the delete); changed
   since, it is asked about like a hand edit. In an imported game, an untagged
   script the import did not take where HEAD now maps a file is kept and asked
   about (only discard is offered), scripts that live only in the place are
   reported, never deleted, and `push --adopt-clean` is refused.
4. **Adopt.** An untagged instance at a mapped path that already equals HEAD
   (same class, same hash; what Rojo left behind) gets the `FoundrySync` tag, so
   a later deletion at HEAD removes it like anything the push wrote.
5. The runner's repo bridge serves exactly those files' committed bytes, on
   `127.0.0.1` and a fixed port: `FOUNDRY_GATE_BRIDGE_PORT` when set, else the
   game's `game.toml` `[ports] push_bridge`, else 34873. Studio's Assistant HTTP
   allow list matches host and port, so a random port would be denied; a busy
   port still falls back to a free one. The coordinator does not pass the
   project's `[roblox] push_bridge_port` to the runner: keep it equal to
   game.toml's. Two games on one machine need two ports.
   Each Edit-DM `execute_luau` chunk (at most 50 files and 512 KB of source)
   fetches its files with **one** `HttpService:GetAsync` (`/b/<id>`, a JSON map
   of path to source, built only from the handed files; a non-UTF-8 file is
   fetched alone from `/f/`), so a first push of the whole AU place (~1700
   files) is about 40 requests, far under HttpService's ~500 a minute. The
   chunk creates missing Folders, writes with
   `ScriptEditorService:UpdateSourceAsync` (`.Source` as a fallback) and tags
   every written instance `FoundrySync=<head12>`. The written files are hashed
   again; any still different is a tooling stop.
6. Tagged instances whose file is gone at HEAD are deleted (deepest first; one
   that still holds children is kept and listed). **An untagged instance is
   never deleted or replaced** by a normal push:
   - an untagged script under a mounted folder that HEAD does not map (a file
     deleted after leaving Rojo, never adopted) is listed by name as
     UNTRACKED: in the push result, as the advisory check
     `host.studio_untracked`, and in `doctor` (`doctor.push_untracked`). It still
     runs in Studio until removed;
   - an untagged instance of the wrong class for HEAD (a `Foo.server.lua`
     renamed to `Foo.lua`) stops the push with its name (WRONG CLASS), and
     `doctor.push` fails.
7. The existing pre-play verify runs unchanged and is the proof.

**One-time cleanup after leaving Rojo: `push --adopt-clean`.** Run it by hand
once (not a dry run): besides the normal push it deletes the untagged scripts
under the mounted folders that HEAD no longer maps and the untagged scripts of
the wrong class, **only scripts with no children**, and prints each one
(`CLEANED ...`; one it would not touch is `NOT CLEANED ...`). Nothing a model
file or other non-pushed file made is ever counted. The gate never runs it.

`save_place` is never called. A Studio restart reverts to the saved place; the
next push is a hash diff, so it writes only what the saved place lacks. HTTP
Requests must be allowed in the TEST place (`doctor.http_enabled`).

**Where the push runs:** the scripted gate's pipeline (`studio_calls`, before
PRE-PLAY verify; the Rojo sync wait is skipped), the fast lane's runner and
baseline (`--sync` on the runner), the bots block, and the merge gate. Auto-heal
answers a stale Studio with `repush` (the retried gate pushes again) instead of
a Rojo restart and reopen; a merge that adds mounts retries without a Rojo
restart. In `manual` mode a stale copy restarts the implementer session (free)
to copy HEAD again; it never goes to the owner.

**Readiness per mode:** `rojo` is a needed service for Studio work, an infra
check before sessions and a `doctor.rojo` row only in `rojo` mode (an explicit
`infra_checks` list still wins). `doctor` shows `doctor.push` (a read-only dry
run: how many mapped files differ) in `mcp_push` mode and the mode itself in
`manual` mode. `foundry-coordinator doctor` warns when `preflight_endpoints`
still probes Rojo in a project that does not use it. The Foundry Client doctor
warns when its Rojo component disagrees with a project's `studio_sync`.

**Switching:** change `studio_sync` on the project settings page and deploy.
To leave Rojo: set `mcp_push` (or `manual`), remove `rojo=...` from
`[automation] preflight_endpoints`, turn the Rojo component off in the Foundry
Client and disconnect the Rojo plugin in Studio (a connected plugin would write
the checkout over pushed code). To go back: set `rojo`, start Rojo, connect the
plugin; Rojo takes the mounted folders over as usual (instances the push made
carry a `FoundrySync` attribute, which nothing in rojo mode reads).

**The `execute_luau` loophole.** Sessions are told never to set `Source` through
`execute_luau`, but the tool can: the gate itself writes Source that way (its
bridge suites, and the `mcp_push` push). The hard deny on the script tools
(lifted only for the implementer in `manual` mode) therefore keeps honest
sessions on the git path; it is not a technical barrier. The proof that Studio
holds HEAD is the gate's pre-play verify, in every mode.

## Which place the gate may use (v0.181.367)

Before anything is written or played, the runner reads the place id and universe id from the open Studio. It checks again before each playtest. This holds for a push, a gate, scripted calls, bot matches and the coordinator's place check, on the workstation and on a slot.

| The open place | A kit game | AnimalUprising |
|---|---|---|
| the LIVE universe, the LIVE place, or a never-publish id | always refused; no flag changes that | refused once its settings hold LIVE ids |
| the game's TEST place (or, with no place id set, a place of its TEST universe) | used | used |
| any other place | refused; both places are named | used, as before |
| a local file (place id 0) | refused | used, as before |
| no TEST id is set, also in a repository with no `game.toml` | refused; the message shows the open place's ids | used, as before |
| Studio does not say its ids, or `game.toml` cannot be read | refused | not asked without LIVE ids |
| a place whose universe Studio does not know yet, while a LIVE universe is set | asked again, then refused | the same |

- The two Studio MCP servers must be on the same place.
- Each write looks at the open place once more, inside Studio, so a place opened in between is not written to.
- The coordinator also keeps the settings' ids in the checkout's git folder (`.git/foundry/place-ids`). A session that runs the runner without `--place-ids` is held to them.
- **The ids** come from the project's settings (`roblox.test_place_id`, `test_universe_id`, `live_universe_id`, `never_publish_place_ids`) and from `game.toml` `[ids]`. For the TEST place the settings win. A LIVE id in either is refused.
- When the two differ, the coordinator's `doctor` and the settings page say so.
- **A slot** has its own place (Access -> Machines). On a slot that place takes the TEST place's part. A place on the slot's never-sync list is refused there too. The router does not save a place for a slot that is LIVE or on such a list.
- A sprint that stops with `wrong place in Studio` waits for the owner. A finished track that stops there keeps its work and tries its merge gate again every few minutes. On the workstation the coordinator checks the place every few minutes and goes on by itself once the TEST place is open.
- `doctor` shows a `doctor.place` row. A `push --dry-run` only warns. The Studio import reads and is not refused, so a Studio-first game can be imported before its ids are known.
- This is a guard for Foundry's own runner. It does not cover a session that calls the Studio MCP tools itself.

## Commands

```
py -m foundry_coordinator.projects.roblox.studio_gate [--repo DIR] [--place NAME] [--timeout S]
    [--run-id ID] [--sync rojo|mcp_push|manual] [--env-prefix P] [--devices A,B]
    [--run-last S1,S2] [--evidence-folder F] [--lock-dir DIR] <cmd>
  doctor                                    preflight; prints FIX lines
  stories  --sprint ID [--story NAME ...] [--background]
  sprint   --sprint ID [--files a,b] [--selection SEL] [--tier A|B|C] [--base REV] [--background]
  baseline --sprint ID [--selection SEL] [--background]
                                            regression at HEAD, recorded as the sprint's baseline.json
  regression --selection ui|full|S45,S46 [--sprint ID] [--background]
  calls    --sprint ID [--suites S1,S2] [--regression none|full|subset:<name>|S45,S46]
           [--tier A|B|C] [--rerun failed|affected|all] [--budget-min M] [--group-min M]
           [--sync-wait-s S] [--background] [--dry-run]
                                            the session gate's Studio half (gate.ps1 NEXT CALLs) as a script
  bots     --sprint ID (--runs B64 | --runs-file FILE) [--files a,b] [--run-min M]
           [--block-min M] [--poll-s S]     a block of bot matches (below)
  push     [--dry-run] [--adopt-clean]      mcp_push by hand (Studio sync modes, above)
  import   [--compare] [--skip-mapped]      the Studio import (3c above)
  place-check                               only the place-instances check (v0.181.336):
                                            PLACE CHECK OK / MISSING / BUSY / ERROR
  status   --sprint ID [--wait [MINUTES]]
  stop-playtest                             stop a solo playtest a killed runner left running
```

AnimalUprising runs the same commands through
`py -m foundry_coordinator.projects.animaluprising.studio_gate` (AU's values, above).

- `--repo` is the game checkout's absolute root, a folder with `.git` and
  `default.project.json` (default: the current directory); anything else is refused.
- `--timeout` is seconds per MCP tool call (default 120; `doctor` caps it at 60).
- `--run-id ID` (or env `FOUNDRY_GATE_RUN_ID`) is the caller's run nonce,
  written into the verdict and `status.json` as `run_id`, so a caller can
  tell its own run from an older one at the same head.
- `--sync` comes only from the command line (the coordinator passes it outside
  rojo mode); without it the runner is in rojo mode.
- `--env-prefix`, `--devices`, `--run-last`, `--evidence-folder` and `--lock-dir`
  win over `game.toml` (the coordinator passes the project's `[roblox]` values
  that are set).
- Sprint ids are letters, digits, `.`, `_` and `-` only.

Examples:

```
set G=py -m foundry_coordinator.projects.animaluprising.studio_gate --repo C:\Roblox\AnimalUprising
%G% doctor
%G% stories --sprint UI-02a --story Hud.normal          # seconds: the inner loop
%G% sprint --sprint UI-02a --files src/client/UI/v3/Hud.lua --background
%G% status --sprint UI-02a --wait                       # blocks up to 8 min (max 9)
%G% regression --selection ui --background              # sprint id regression-ui
```

**`doctor`** checks the official and community servers, the Studio window,
Edit mode, ShowDevelopmentGui, HTTP, the story harness, GateRunner and
RegressionIndex, the `AU_*` devices, Rojo and Lune. It prints one line per
check, one `FIX <check>: <what to do>` line per problem, then
`DOCTOR READY` or `DOCTOR NOT READY`.

**`stories`** runs the gate file's stories (all, or the `--story` names) and
their Edit-mode focus walks, then the console check. No host checks, no
playtest, no evidence block. Use it while writing code.

**`sprint`** is the full gate described above. `--files` is merged with the
gate file's `files`. The regression selection is `--selection`, else the gate
file's `selection`, else computed from the changed files (below). `--base`
(default `HEAD~1`) is the base for the comment-only `Remotes.lua` test.

**`regression`** runs only the CALL plan for a selection (one fresh playtest
per suite), plus the console check. Without `--sprint` the id is
`regression-<selection>`. Use `--selection full` unattended at the end of a
batch.

**`--background`** starts the same command detached, prints
`GATE <ID> STARTED pid=...` and the exact `status` command, and exits 0. Use
it whenever a gate may outlast a shell call's timeout (Kilo). Output goes to
`.plan/tmp/gate/<ID>/run.log`.

**`stop-playtest`** takes the runner lock and calls the community
`solo_playtest` stop: cleanup after a runner was killed mid-playtest. Exit 0
stopped, 1 stop failed, 2 BUSY (another runner holds the lock) or no MCP.

**Runner lock.** Every command but `status` (`doctor`, `stories`, `sprint`,
`baseline`, `regression`, `calls`, `bots`, `push`, `import`, `place-check` and
`stop-playtest`; not `calls --dry-run`) takes `.plan/tmp/gate/runner.lock` (pid,
sprint, mode) while it drives Studio. `calls`, `bots`, `push` (not with
`--dry-run`), `import` and `place-check` also take the shared `studio.lock`. A second runner prints `GATE <ID> BUSY: another
studio_gate runner is driving Studio (...)` (`doctor` / `stop-playtest`:
`BUSY: ...`; `push`, `import`, `place-check`: `PUSH BUSY`, `IMPORT BUSY`,
`PLACE CHECK BUSY`) and exits 2 without touching the other run's `status.json`;
`--background` checks the lock before it starts. A lock whose pid is dead is
stale and taken over.

**`status`** reads `status.json` and `latest/<mode>.json` for the running
mode (falling back to `latest.json`). Without `--wait` it
answers at once; with `--wait` it polls (every 5 s, `FOUNDRY_GATE_POLL_SECONDS`)
for up to 8 minutes by default, 9 at most, so it fits one Kilo command.
While running it prints `PHASE <phase> <progress>` lines and ends with
`GATE <ID> RUNNING ... re-run: <command>`. When done it prints the non-PASS
checks, `RESULT ...` and the summary line. A runner whose pid is gone before
it wrote `done` is reported as `GATE <ID> ERROR`.

### Affected suites (file → suite map)

Without an explicit selection, `sprint` maps the changed files onto
`tests/RegressionIndex.lua`. A suite is hit when a changed file is its
`tests/<file>.lua`, is listed in its `files`, is a mount leaf of the same
name, or (for `src/` files) its module name appears in the suite's source.
These map to the `ui` subset instead of every suite that reads them:
`src/shared/Config/Strings.lua`, `src/shared/Config/Ui.lua`, a comment-only
`src/shared/Net/Remotes.lua` edit, and any unmapped `src/client/UI/` file.
No hit means no regression (`regression.selection` SKIP, not required).

## Bot matches: the `BOT_MATCHES` request and the `bots` mode

Added 2026-11-13; run once against the workstation Studio the same day (one wave-1
Skirmish run, 3.2 minutes, `BOTS BOTCHECK PASS`) and deployed. Not yet run on a slot.
A bot match (`BotRunner.RunMatch`, 37-49 minutes for a Full
match) used to need a session that polled it to the end, and a match whose
session ended early lost Studio to the next gate. A sprint under
`[studio_calls]` now asks for a block of matches the way it asks for a gate.
Its session ends a turn with one block:

    ```BOT_MATCHES
    {"runs": [
      {"label": "C1", "persona": "Builder", "players": 1, "length": "Full",
       "seed": 20261016, "speedup": 4, "stopAtWave": 3},
      {"label": "C2", "persona": "Builder", "players": 4, "length": "Skirmish",
       "seed": 20261016, "speedup": 4, "stopAtWave": 3}
    ]}
    ```

- **Per run:** `persona` or `squad` (a list of personas), `length` (always
  required: a fresh profile's first match is a Skirmish otherwise), and
  optionally `players`, `seed`, `speedup`, `stopAtWave`, `maxSimSeconds`,
  `scalingPlayers`, `difficulty`, `hardcore`, `noClient`. They go to
  `RunMatch` as given; the last three are passed through for a harness that
  knows them. `label` names the run and its report file (default
  `<persona>x<players>_s<seed>`; one per run). `init: false` skips
  `MatchService:Init()`.
- **Per block:** `runMinutes` (one run's wall budget; default `[studio_calls]
  bot_run_budget_minutes`, 75), `blockMinutes` (default runs x (run budget +
  10); never above `bot_block_budget_minutes`, 600), `files` (more files for
  the source check). At most 24 runs.
- An unknown key, a wrong type or a `STUDIO_GATE` block in the same turn is
  refused with one prompt that says why; nothing is ignored.

**What the coordinator does.** One detached process holds `runner.lock` and
`studio.lock` (owner `studio_gate`) for the whole block. Before the first
run it checks that Studio is in Edit (a Studio in Play is never stopped: the
block ends as a tooling error) and that the live sources equal HEAD
(`GateRunner.verifyLive` on `src/server/Dev/Playtest/BotRunner.lua` plus
`files`). Then, for each run:

1. a fresh play session (`solo_playtest`);
2. in the server VM: `Dev.PlaytestBots = true`,
   `AfkService:SetEnabledForTest(false)`, `MatchService:Init()`,
   `BotRunner.RunMatch{...}`;
3. `BotRunner.Status()` every 45 s. Each poll rewrites `status.json`, which
   is what `[studio_calls] stale_status_minutes` watches: a match of any
   length is quiet, a runner that hangs is stopped;
4. `BotRunner.Report()` saved as
   `docs/progress/PT_REPORTS/<stamp>_<label>.md`;
5. `AfkService:SetEnabledForTest(nil)`, `Dev.PlaytestBots = false`, the play
   session stopped.

A run over its budget gets `BotRunner.Stop`, its partial report is saved and
it is recorded `TIMEOUT`; a run whose play session stops answering is
`FAILED`; the block goes on with the next run either way. Only MCP servers
that are gone (Studio closed) end the block.

**What comes back.** One line per run in
`docs/progress/<ID>_bot_matches.txt`:

    BOTRUN C1 Defeat waves=2 match_s=419.69 wall_min=9.3 report=docs/progress/PT_REPORTS/20261113-211409_C1.md
    BOTRUN C2 TIMEOUT waves=- match_s=- wall_min=75 reason=not finished after 75 min, stopped (...)

The coordinator commits that file and the reports, writes the event
`bot_matches_done` (or `bot_matches_error`) and sends the session one prompt
with the same lines. A tooling error stops the task BLOCKED with the reason,
as a gate's does.

**Left to the plan:** which runs, and reading each report (`meta.totalWaves`,
`meta.seedBuilt`, the anomalies) before its numbers are used. The runner
takes no checkpoint captures (`PopCaptures()` is not polled) and plays one
match per play session.

**Text for a game plan:**

> Bot matches run as a block the coordinator plays: end your turn with one
> `BOT_MATCHES` block (docs/STUDIO_GATE.md "Bot matches" in the Foundry repo),
> one entry per run with `label`, `persona`, `players`, `length`, `seed`,
> `speedup` and the cut (`stopAtWave`). Do not start a playtest or take
> `studio.lock` for these runs yourself. You get one line per run and the
> report paths under `docs/progress/PT_REPORTS/`; read each report, check
> `meta.totalWaves` and `meta.seedBuilt`, then go on. List
> `docs/progress/PT_REPORTS/**` in "Files this sprint may change".

**A Studio slot.** A slot-bound track's block runs inside the slot through
the same wrapper as its gate (`slots.run`); the reports come back with the
gate folder and are put under `docs/progress/PT_REPORTS/` on the host.

**By hand** (no coordinator; the same runner):

    py -m foundry_coordinator.projects.animaluprising.studio_gate --repo C:/Roblox/AnimalUprising bots --sprint <ID> --runs-file runs.json

`runs.json` is the list of runs or the whole `BOT_MATCHES` object. The last
line is `BOTS <ID> PASS|FAIL|ERROR` (exit 0 / 1 / 2).

## Gate file: `docs/progress/<ID>_gate.json`

Written with the sprint's one-page plan. **Read from HEAD** (`git show
HEAD:docs/progress/<ID>_gate.json`), never the working tree: commit the
gate file before running a sprint gate. `sprint` fails `host.gate_plan` when
it is not committed at HEAD (also when it exists only in the working tree);
`stories` stops with an error. `tests/RegressionIndex.lua` is also read
from HEAD. Every key is optional.

```json
{"schema": 1,
 "stories":  [{"name": "Hud.normal", "module": "ReplicatedStorage.TestLib.SampleStory",
               "fixture": {"hp": 80}, "sizes": ["1920x1080", "390x844"]}],
 "wiring":   [{"id": "hud.snapshot", "vm": "server", "code": "return ...",
               "expect": "PASS: W1", "tightBefore": false}],
 "touch":    [{"id": "hit.sizes", "vm": "client", "code": "return ...", "expect": "PASS:"}],
 "focus":    ["HudV3", {"id": "hud", "story": "Hud.normal"}, {"id": "menu", "panel": "MenuV3"}],
 "files":    ["src/client/UI/v3/Hud.lua"],
 "selection": "ui"}
```

| Key | Meaning |
|---|---|
| `stories[]` | `name` (screen.state), `module` (dotted datamodel path to the story ModuleScript), `fixture` (any JSON, passed to the story), `sizes` (default all five) |
| `wiring[]`, `touch[]` | Luau snippets run in the playtest. `vm` is `server`, `client` (default) or `edit`. PASS when a line starts with `expect` (default `PASS:`) and no line starts with `FAIL:`. |
| `focus[]` | a panel name or `{"panel"}`: `FocusWalk.run` in the client VM during the playtest; `{"story"}`: the story mounted in Edit mode and walked. PASS needs a `PASS: FOCUS` line. |
| `files[]` | files under test, merged with `--files` |
| `selection` | regression selection; overrides the file → suite map |

## Verdict JSON (schema 1)

Written to `<AU repo>/.plan/tmp/gate/<ID>/<head12>.<mode>.json` (for
example `0123456789ab.sprint.json`), copied to `latest/<mode>.json` and
`latest.json`. A `stories` or `regression` run can never overwrite or stand
in for the sprint verdict. Read by the coordinator (docs/FAST_LANE.md) and by
training (`ingest gate`, docs/TRAINING_DATA.md), which reads only
`<head12>.<mode>.json` and legacy `<head12>.json` files (never `latest/`,
`latest.json`, `status.json`, `gate_expect*.json`, `*.raw.log` or
`*.vision.json`) and labels only `mode: "sprint"` verdicts (a legacy file
without `mode` counts as sprint).

```json
{"schema": 1, "sprint": "UI-02a", "head": "<40-hex>", "mode": "sprint", "run_id": "<nonce>",
 "started": 1792500000.0, "finished": 1792500600.0, "result": "PASS",
 "checks": [{"id": "host.clean_tree", "result": "PASS", "required": true,
             "detail": "files under test committed", "artifacts": []}],
 "captures": [{"story": "Hud.normal", "size": "1920x1080",
               "path": "docs/evidence/UI-v3/UI-02a/Hud.normal@1920x1080.png",
               "capture_size": "1920x1080", "geometry_defects": 0,
               "layout_lines": ["PASS: UI-LAYOUT ..."], "summary": "..."}],
 "regression": {"selection": "ui", "suites": {"S45": "PASS"}, "tally": "<raw tally text>"},
 "summary_line": "GATE UI-02a PASS", "error": null}
```

- `mode`: `sprint`, `stories` or `regression`; also in the file name.
- `run_id`: the `--run-id` / `FOUNDRY_GATE_RUN_ID` value, `""` when none.
- `result`: `PASS` only when there is at least one required check and every
  required check is `PASS`; `ERROR` when the runner itself failed (`error`
  holds the exception); otherwise `FAIL`.
- `checks[].result`: `PASS`, `FAIL`, `SKIP` or `UNKNOWN`. `detail` is at most
  500 characters.
- `head` is all zeros when `git rev-parse HEAD` failed.
- `regression` is `null` when no CALL plan ran.

Check ids:

| Prefix | Checks |
|---|---|
| `host.*` | `head`, `gate_plan`, `clean_tree`, `crlf`, `hash_expect`, `no_code` (tier C), `live_hash`, `playtest`; in `mcp_push` also `studio_push` (the push's summary); in `mcp_push` and `manual` with a `tests/place_instances.json`, `place_instances` (models in the place); and the advisory (not required) `studio_untracked`, `studio_hand_edits`, `studio_hand_edits_kept` and `studio_place_only` |
| `lune.*` | `specs`, `negative_control` |
| `story.<name>@<WxH>` | one per story and size; `story.none` when nothing was selected |
| `wiring.<id>`, `touch.<id>`, `focus.<id>` | the gate file's checks |
| `regression.<suite>` | one per suite in the tally (a SKIP suite is not required); `regression.verdict`, `regression.plan`, `regression.selection` |
| `console.errors` | new console errors since the run started |

`leak.*` (20× open/close with scene analysis) is reserved in the spec.
**TODO:** not implemented yet.

`status.json` (while running, removed at a background start, `phase: "done"`
at the end):

```json
{"sprint": "UI-02a", "pid": 1234, "started": 1792500000.0, "phase": "stories",
 "progress": "3/10", "updated": 1792500100.0, "mode": "sprint", "run_id": "<nonce>",
 "playing": false}
```

Phases: `starting`, `host`, `stories`, `playtest`, `wiring`, `touch`,
`regression`, `tally`, `done`.

## Evidence outputs

All under the AU repo:

| Path | What | In git |
|---|---|---|
| `.plan/tmp/gate/<ID>/<head12>.<mode>.json` | the verdict (older runs: `<head12>.json`) | no (`tmp/`) |
| `.plan/tmp/gate/<ID>/<head12>.<mode>.raw.log` | every payload and raw output, appended per run | no |
| `.plan/tmp/gate/<ID>/latest/<mode>.json`, `latest.json` | copies of the latest verdict per mode / overall | no |
| `.plan/tmp/gate/<ID>/status.json` | progress | no |
| `.plan/tmp/gate/runner.lock` | held while a runner drives Studio | no |
| `.plan/tmp/gate/<ID>/run.log` | stdout of a `--background` run | no |
| `.plan/tmp/gate/<ID>/gate_expect.json`, `gate_expect_full.json` | FNV hash maps | no |
| `docs/evidence/UI-v3/<ID>/<story>@<WxH>.png` (`.webp` with `picture_format = "webp"`) | captures | yes, committed by the session |
| `docs/progress/<ID>_EVIDENCE_RAW.log` | one `=== GATE studio_gate (sprint) ===` block per `sprint` run, one line per check, `VERDICT JSON <path>`, ending `GATE <ID> PASS\|FAIL` | yes |

**Reference renders and contact sheet** (separate commands, stdlib only):

```
py -m foundry_coordinator.projects.animaluprising.reference_render --workspace C:\Roblox\AnimalUprising [--story S ...] [--size 390x844 ...] [--browser PATH] [--out DIR]
py -m foundry_coordinator.projects.animaluprising.review_sheet --workspace C:\Roblox\AnimalUprising --sprint UI-02a [--verdict PATH] [--references DIR] [--out DIR]
```

- `reference_render` renders the approved HTML mocks listed in
  `docs/design/ui-overhaul/v3/references.json` (`{"Hud.normal":
  "prototype/hud.html#normal"}`) with headless Edge or Chrome, to
  `docs/design/ui-overhaul/v3/references/<story>@<WxH>.png`. Exit 0 all frames
  at the exact size, 1 some failed, 2 setup error (no browser, no mapping,
  unknown story).
- `review_sheet` builds `.plan/tmp/review/<ID>/index.html`: rows are stories,
  columns are sizes, each cell shows the capture next to the reference, the
  defect count, the FAIL layout lines and, when `<head12>.vision.json` sits
  next to the verdict, that cell's vision findings. Nothing reads it back.

**TODO:** neither the runner nor the coordinator builds the contact sheet
yet, and the coordinator does not write `<head12>.vision.json`; run
`review_sheet` by hand. Vision verdicts are stored in the coordinator
(`model_visual_review` events and the approval record).

## Exit codes

| Code | Meaning |
|---|---|
| 0 | PASS (`doctor`: ready; `--background`: started) |
| 1 | FAIL |
| 2 | not ready (`doctor`), runner/tooling error (`result: ERROR`), BUSY (another runner holds `runner.lock`), or `status` with no result yet, no run, or a dead runner |

The last line is always the summary: `GATE <ID> PASS|FAIL`, `DOCTOR READY|NOT
READY`, or a `GATE <ID> STARTED|RUNNING|NONE|ERROR|BUSY ...` line.

## Known limits

- **Edit-mode inset (about 20 px).** In Edit mode the default ScreenGui
  insets differ from Play. The harness mounts stories in
  `StarterGui.__StoryHarness` with `ScreenInsets = None` and checks against
  the ScreenGui's own rect, so geometry equals the device size. Edit-vs-Play
  insets for real screens are still verified inside UI-02a.
- **Edit `require` cache.** The Edit VM caches `require` per ModuleScript
  instance, so a Rojo edit to `TestLib` would never be seen (KNOWN_ISSUES 42).
  The runner keeps a fresh clone of the whole `TestLib` folder
  (`ServerStorage.__AU_TestLib_fresh`) and rebuilds it when any source
  changes; the harness requires a fresh clone of the story module on every
  mount.
- **Play-VM require cache.** Official `execute_luau` (Server) has a separate
  require cache, so play-VM checks go through the community eval tools
  (HK-G2), as before.
- **Bridge suites in the client VM** are not run (the runner runs a bridge
  suite in the server VM or the Edit VM only) and are
  recorded `UNKNOWN`, which keeps a gate red if the suite is required.
- **No touch or gamepad injection.** VirtualInput has neither, and the runner
  uses no mouse clicks either. Checks are functional only: named
  `ButtonActions` activations, the focus-graph walk and hit-size rules.
  Physical click, touch and pad testing happens in Victor's playtests.
- **Studio lock.** When the coordinator runs the gate it holds the project's
  exclusive locks (Studio, Rojo). Every runner, manual or not, also takes
  `runner.lock`, so two runners never drive Studio at once; that lock does
  not stop a session or helper calling Studio tools directly, so do not run
  a gate while one does. The coordinator releases a `studio.lock` its task no
  longer needs, but not while the workstation Studio is in Play (a bot match
  outlives its session): it asks `get_studio_state` first (read-only, 5 s),
  keeps the lock (event `studio_lock_kept`) for at most `[automation]
  studio_lock_playtest_keep_minutes` (default 120, 0 = off), then releases it
  (event `studio_lock_keep_cap`).
- **A playtest nobody owns is stopped.** The self-repair sweep asks the
  workstation Studio for its mode whenever nothing owns it: no live gate
  runner, no `studio.lock`, no main session that called a Studio tool within
  `[automation] studio_idle_minutes`, no track lease, no queued scripted run,
  no write-access Lead call and no owner reservation (`studio-reserve`). In
  Play that way for `[automation] self_heal_stale_playtest_minutes` (default
  10, 0 = off), the playtest is stopped (`self_heal` event, rule
  `stale_playtest`, naming the task whose run was last in Studio). The next
  sweep records what came of it (`stale_playtest_stopped`, with the stop
  command's own line); after three requests that did not end it, one alert
  (class `watch`). To play in the TEST Studio yourself for longer than that,
  reserve it first. A slot's Studio is not covered: a killed slot run always
  stops its own playtest.
- **Preparation counts as progress.** While the runner reads its stored
  verdicts and diffs them against HEAD (before `preflight`), it rewrites
  `status.json` every few seconds with where it is (`starting`, `carry
  12/134`), so `[studio_calls] stale_status_minutes` does not stop a runner
  that is working.
- **`doctor` does not check** the Scene Analysis beta, display scaling or the
  viewport size.
- The Roblox Assistant `playtest` subagent is advisory and never part of the
  verdict.

## Troubleshooting (doctor messages)

| Check | Message / symptom | Fix |
|---|---|---|
| `doctor.official_mcp` | cannot start, or no `execute_luau` tool | Open Roblox Studio with its MCP server enabled; `%LOCALAPPDATA%\Roblox\mcp.bat` must exist. |
| `doctor.community_mcp` | cannot start, or no `capture_screenshot` | Install Node.js, run `npx -y @chrrxs/robloxstudio-mcp@3.6.0` once, enable its Studio plugin. |
| `doctor.studio` | `need exactly one Studio ..., found N (open: ...)` | Close the extra Studio windows, or pass `--place NAME`. |
| `doctor.edit_mode` | `mode=play` | Stop the playtest. `mode=unknown` is UNKNOWN: check `get_studio_state`. |
| `doctor.datamodel` | `execute_luau (Edit) failed` | Check the Studio output window; usually a plugin or permission dialog. `doctor` writes no raw log. |
| `doctor.show_dev_gui` | `False` | Set `StarterGui.ShowDevelopmentGui = true`. |
| `doctor.http_enabled` | `False` | Game Settings → Security → Allow HTTP Requests. |
| `doctor.story_harness` | `False` | Commit `tests/lib/StoryHarness.lua` and let Rojo sync it (or push / copy it: Studio sync modes) to `ReplicatedStorage.TestLib`. |
| `doctor.gate_runner` | `GateRunner=False` or `RegressionIndex=False` | Rojo sync (or push / copy) `ServerScriptService.GateRunner` / `RegressionIndex`. |
| `doctor.devices` | `missing AU_...` | Create the device in the Device Emulator (Name, Width, Height, PixelDensity 96). Normally `doctor` creates it. |
| `doctor.rojo` | `port 34872: ...` | Start the one `rojo serve` on that port (AU `docs/ENVIRONMENT.md`) and connect the plugin. Only in `rojo` mode. |
| `doctor.push` | `N mapped file(s), M differed ...` | `mcp_push` mode only, read-only. Differences are normal: the next gate (or `push`) writes them. FAIL names what the push cannot read (project file, an uninstalled `Packages/`). |
| `doctor.sync` | `studio_sync = manual ...` | `manual` mode only: informational. |
| `doctor.lune` | `not on PATH` | `rokit install` in the AU repo. |

During a run:

- `story.<name>@<size>` UNKNOWN `mount output unparsable`: the harness threw
  before returning JSON; the raw log has the Studio text.
- `capture WxH != WxH`: Studio was minimised or the viewport is smaller than
  the device; restore Studio and re-run.
- `host.playtest` UNKNOWN `no player in world after start`: a modal dialog or
  a failing server boot; check the console, then `regression --selection ui`.
- `status` says `ERROR runner pid ... is not running`: read
  `.plan/tmp/gate/<ID>/run.log`; if Studio is still in Play, run
  `stop-playtest`.
- `GATE <ID> BUSY`: another runner holds `runner.lock`; wait for it
  (`status --sprint <its ID> --wait`), do not delete the lock by hand.
- `host.gate_plan` FAIL `... is not committed at HEAD`: commit
  `docs/progress/<ID>_gate.json` and re-run.

## Tests

`tests/coordinator/test_mcp_stdio.py` and `tests/coordinator/test_studio_gate.py`
(fake MCP server in `tests/coordinator/fixtures/fake_mcp_server.py`; no live
Studio), `tests/coordinator/test_reference_render.py`,
`tests/coordinator/test_review_sheet.py`.
