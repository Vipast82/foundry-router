# Studio sync: how code gets from the repo into Studio

The game's code lives in git, in `src/`. Studio runs a copy of it. "Studio sync" is how the copy gets there. There are three modes. This game uses **{{STUDIO_SYNC}}** (`game.toml` `[game] studio_sync`).

Every mode keeps `default.project.json`, the project map. It says which file becomes which script in Studio (for example `src/server` becomes `ServerScriptService.Server`). Foundry's push, the Lune tests, `GateRunner` and the gate all read it, so it stays in the repo even when Rojo is not used.

| Mode | Who copies the code | Needs on the owner's machine |
|---|---|---|
| `rojo` | Rojo, all the time | the Rojo CLI (from `rokit.toml`) and the Rojo Studio plugin |
| `mcp_push` | Foundry, when a sprint needs Studio | Studio's own MCP server (Foundry writes the scripts with its `execute_luau`); HTTP Requests on in the TEST place |
| `manual` | a person, by hand | nothing extra |

Agents never type code into Studio in any mode. Code is written in `src/` files and committed; tests run against what is committed.

## rojo

- A `rojo serve` runs in the background on the port in `game.toml` `[ports] rojo` ({{ROJO_PORT}}). The Rojo plugin in Studio connects to it and copies every change to a file into the place within a second or two.
- There is one serve per machine for this game, run from the main checkout. Never serve a track worktree.
- Rojo does not reload `default.project.json` by itself. When that file changes, the serve is restarted (`docs/COORDINATOR_GUIDE.md`).
- If the plugin loses the connection, the session reports it and Foundry reopens the TEST place so the plugin reconnects. **Plugins → Rojo → Connect** is only needed when that does not work.
- Rojo writes the file's text into the script. If someone changed that script in Studio, Rojo replaces the change. So in this mode, edit the file, not the script in Studio. If you did change a script in Studio, copy the change into the file and commit it before the next sync.

## mcp_push

- There is no Rojo. When a sprint needs Studio (a gate, a check), Foundry sends the committed scripts into the open TEST place through Studio's own MCP server (`execute_luau` in the edit place). The code it runs fetches them from a small local bridge on `127.0.0.1`, port `game.toml` `[ports] push_bridge` ({{PUSH_BRIDGE_PORT}}).
- **HTTP Requests must be on in the TEST place.** In Studio, with the TEST place open: **File > Game Settings > Security > Allow HTTP Requests** → on → **Save**. Turn it on in the TEST place only. Without it the push cannot fetch anything and the doctor check fails.
- Foundry tags each script it pushes (`FoundrySync`), so it knows which scripts it owns.
- What is pushed: Luau scripts (`.lua`, `.luau`) at the places the project map names. Models (`.rbxm`, `.rbxmx`) and data files (`.json`, `.csv`, `.toml`) are not pushed. Keep models in the place: scripts live in git, models live in the place (see Models below).
- The first time, run a dry run and the doctor before a real gate: the dry run lists what would change and writes nothing.
- Studio slots (Foundry's Studio machines) push the same way: their Rojo stays stopped while the game uses `mcp_push`, and the slot's doctor checks a dry-run push.
- **Every game that uses a Studio slot needs HTTP Requests on in the slot's place, whatever its sync mode**: the slot's doctor reads the setting and fails without it, and a failed doctor holds the slot's gates.

## manual

- Nobody copies code automatically. After a commit, a person copies the changed scripts into Studio by hand, using the project map to find where each one goes.
- Foundry still runs the Lune tests and the checks. A Studio check that reads a script compares it with the committed file (an FNV-1a hash), so a script that was not copied, or was copied wrong, fails the check instead of passing on old code.
- This mode is for small games, or for a first look at a game before choosing `rojo` or `mcp_push`.

## Models (mcp_push and manual)

- Models, parts, UI and other non-script instances live in the TEST place, not in git. Change them in Studio.
- A sprint that changes models says so in its plan: a line `Models: <what changes in the place>`.
- `tests/place_instances.json` lists the instances your tests need from the place, for example `{"instances": [["Workspace", "Map", "Arena"], "ServerStorage.Enemies"]}` (a list of names, or one string split on `.`; at most 500). Before each Studio step the gate checks they exist (`host.place_instances`); when one is not there it stops before testing and names the missing ones (add them in Studio and save the place). A Studio slot checks its own place. A list over 500, or one git cannot read, stops the gate too.
- For history, a model can be saved as a snapshot under `assets/models/` (the Studio MCP tool `export_rbxm`). Keep it out of the project map: a mapped model file that a sprint changes stops the gate.
- With `rojo`, models are files Rojo builds, as before; the list is not checked.

## Changes made in Studio by hand

People sometimes change a script directly in Studio. **Foundry never silently overwrites a Studio edit. It keeps it and asks.**

- Each push records on every script what it wrote (the `FoundrySyncHash` attribute). Before each push, Foundry checks every script it tagged. If the script in Studio differs from both what Foundry last pushed and what is committed, someone changed it by hand.
- Foundry leaves that script alone. It saves the hand edit to a `studio-edits/<date>-<id>` branch (made on the commit that was pushed, so the branch's own change is exactly the hand edit) and puts an item in the Inbox with three choices:
  - **accept**: the hand edit goes onto the main branch at the next safe point (Repo changes), then the push brings Studio up to date;
  - **merge**: the branch is merged with the newer committed changes at the next safe point. If the same lines changed on both sides, the merge stops, nothing lands and the item comes back with the reason: choose accept or discard then;
  - **discard**: push the committed version over it, after a confirm that names the scripts. The hand edit stays on its branch.
- Accept and merge land through Repo changes (Automation → Repo changes), so that must be on for the project.
- If Foundry cannot tell which commit a script was last pushed from (it is not part of the main branch's history), only discard is offered: compare the branch by hand and commit what you keep.
- If you edit the script again, or put it back the way it was, the old item closes by itself; a new one shows what Studio holds now.
- A script the main branch deleted but you edited in Studio is kept, not deleted, and asked about the same way.
- Until the owner answers, sprints that touch those scripts wait. Other sprints go on. A gate whose sprint changes one of them stops instead of testing over the hand edit.
- A script pushed before this check existed has no record yet. Its first push after the update overwrites it as before; from then on it is checked.
- A Studio slot's place is its own: a hand edit made in a slot's Studio (on its desktop) is asked about the same way, and the Inbox names the slot ("in slot-1's Studio"). Answering it changes only that slot's Studio.
- In `rojo` mode, Rojo itself replaces Studio edits (see above), so the safe habit there is to edit files only.

## A game that lives in Studio first

A game that so far lives only in a Studio place gets its scripts into the repo once, with the Studio import. Until it has landed, no sprint starts (the project's readiness says "waiting for the Studio import").

1. On your own workstation, open the place in Studio.
2. In the game repo, run `python -m foundry_coordinator.projects.roblox.studio_gate --repo <the repo> --sync mcp_push import` (with the same Python Foundry uses). It reads every script and commits them under `src/studio/` on an `import/<date>-<id>` branch. Nothing in Studio changes. It lists what it did not take: models, UI and other instances stay in the place, and so do scripts inside them.
3. Approve the import in the Inbox (it lands through Repo changes, which must be on), or discard it and run it again. `... import --compare` checks the waiting import against Studio again before you approve.

After it lands, the first push marks the scripts that match. A script you change in Studio between the import and that first push is kept and asked about like any other hand edit. Scripts that stay in the place (in models, UI, disabled ones) are never deleted by Foundry. Code under `src/studio/` is your own as Studio holds it: the pre-commit hook does not format or lint it. Keep `.foundry/studio-import.json`: it is how Foundry tells your Studio edits apart.

The import stops before writing anything when a script holds what looks like a password or key (move it out of the script), or when your scripts sit in folders the template already uses, such as ReplicatedStorage.Shared (rename the folder in Studio, for example to GameShared, and import again).

## Release builds

- With the Rojo CLI installed: `rojo build release.project.json` makes the release place file, and `tools/release/check_build.luau` checks it (`docs/PIPELINE_RUNBOOK.md` §2).
- Without Rojo: the release build comes from a place saved in Studio (**File > Save to File**). `python tools/assets/roblox_cloud.py publish-test --release --file <that file>` runs the same `tools/release/check_build.luau` check on it and publishes it to TEST only if it passes.
- LIVE is never published by a session in any mode (`docs/runbooks/UPDATE.md`).

## Changing the mode

Change `studio_sync` in `game.toml` and in the project's settings in Foundry together. Going to `rojo` needs the Rojo line in `rokit.toml` (a game seeded with the Rojo fallback has it already) and the Rojo plugin in Studio. Going from `rojo` to `mcp_push` needs HTTP Requests on in the TEST place.
