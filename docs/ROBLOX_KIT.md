# The Roblox kit

The kit is Foundry's starter for a new Roblox game. Source: the Roblox game factory plan,
sections 4, 7.1 and 12 (`docs/plans/ROBLOX_GAME_FACTORY_PLAN.md`). AnimalUprising does not use it.
AU keeps its own repo and its AU adapter shim.

## What is in it

| Path | What |
|---|---|
| `kits/roblox/kit.toml` | Kit name and version. File lists: `rojo_only` (Rojo games only), `asset_pack` (kept with `--assets on`), `verbatim` (copied byte for byte). |
| `kits/roblox/KIT_VERSION` | The kit version. Read the file for the current one (v0.181.334 made it 1.1.0, v0.181.340 1.2.0, v0.181.341 1.3.0, v0.181.370 1.4.0, v0.181.373 1.6.0, v0.181.374 1.7.0, v0.181.376 1.7.1, v0.181.379 1.7.2; later releases raise it). |
| `kits/roblox/template/` | The game repo. Every file is neutral; the gate is green on day one with one sample service, three Lune specs (the sample service, the environment rule and the visual harness's VisDiff), one Studio check and one regression row. |
| (removed in v0.181.340) `kits/roblox/agent_config.template.jsonc` | Nothing ever read it: a game's Kilo or OpenCode config comes from the router's settings (`foundry_coordinator/kilo_config.py`, `agent_config.py`). |
| `contrib/skills/roblox-fast-lane`, `roblox-runtime-gate`, `roblox-sprint-resume`, `roblox-blender-asset` | The kit's core skills. A track never hides them. |
| `foundry_coordinator/projects/roblox/adapter.py` | `RobloxGameAdapter`, the coordinator side of a kit game. |
| `foundry_coordinator/projects/roblox/studio_gate.py` | The Studio gate runner. It reads the game's `game.toml`. |
| `foundry_coordinator/projects/roblox/project.example.toml` | The first project settings for a kit game. OpenCode is the example client. |

Template files can hold these:

- **Tokens:** `{{GAME_NAME}}`, `{{PROJECT_ID}}`, `{{REPO_NAME}}`, `{{PACKAGE_NAME}}`,
  `{{ENV_PREFIX}}`, the four experience ids, `{{ROJO_PORT}}`, `{{PUSH_BRIDGE_PORT}}`,
  `{{STUDIO_SYNC}}` and `{{KIT_VERSION}}`.
- **Marker blocks:** `kit:rojo-only`, `kit:rojo-pin` (also kept with `--rojo-fallback`) and
  `kit:assets`.

The seed refuses any token it does not know, and any token or marker it cannot fill.
`tests/test_roblox_kit_template.py` renders the template and checks the result.

## game.toml

The game's identity, in the game repo: name, project id, env prefix, kit version, studio_sync,
ports, the test and live ids, and the gate's devices, run-last suites and evidence folder.

- The repo's tools and the kit's runner read it.
- In-place Luau reads the same ids from `src/shared/Config/GameConfig.lua`.
- Secrets never go in it. `[secrets] open_cloud_key` names a secret-store entry.

The project's `[roblox]` settings on the router win over game.toml for the runner. The
coordinator passes the ones that are set as flags.

## Seeding a new game

The owner makes the empty repo first: on GitHub or another host, or on the LAN git server. The
New Roblox game page makes a LAN repo itself (v0.181.333): it makes the private repo and its deploy
key on the enrolled git server and puts the clone URL in the draft (docs/INSTALL_GIT_SERVER.md).
Then:

```
python -m foundry_coordinator new-game --id crashmageddon --name Crashmageddon \
    --repo https://github.com/<owner>/Crashmageddon.git --sync mcp_push \
    --client opencode --assets on
```

The seed then works in this order:

1. It checks the values, and refuses when `<profiles>/<id>/` already holds a `project.toml` or a
   `project.draft.toml`.
2. It clones the repo, or opens a local folder. It refuses a repo with commits on either side.
3. It renders the template.
4. It writes `.foundry/kit.lock`: the options and every file's sha256.
5. It commits `kit: initial v<kit version>`. The hooks run. If rendering or the commit fails, it
   takes back what it added (a clone it made from a URL too), so it can be run again.
6. It writes `<profiles>/<id>/project.draft.toml`. Review the draft, rename it to
   `project.toml` (or paste it into Automation -> Settings) and deploy.
7. With `--push`, it pushes once, but only after you type `yes` (or pass `--yes`). A failed push
   keeps the commit and the draft.

Options:

- `--sync rojo|mcp_push|manual`: how Studio gets the code.
- `--rojo-fallback`: keeps the Rojo pins in a non-Rojo game.
- `--studio-only`: the game lives only in Studio; the draft sets `[roblox] studio_import`, so no
  sprint starts before the Studio import lands. Not with `--sync rojo`.
- `--assets on|off`: the asset pack and `[roblox] asset_pipeline`. On = Blender, Media_Gen's 3D models and the asset judge. Off = none of the three.
- `--client opencode|kilo`: the coding client.
- `--env-prefix`, `--package-name`, the experience ids (`--test-universe`, `--test-place`,
  `--live-universe`, `--live-place`) and the ports (`--rojo-port`, `--push-bridge-port`).
- `--dest`: where a URL is cloned (default: `<source root>/<repo name>`).
- `--branch`: the work branch (default `main`).
- `--push-url`: when pushes go somewhere other than the clone URL.
- `--git-hosting github|lan|both`, `--git-provider github|forgejo|plain`, `--ssh-host-key`,
  `--web-url`: the Git hosting card in the draft.
- `--draft-dir`: where `<id>/project.draft.toml` goes (default: `foundry_coordinator/projects`).

No secret is read or written.

### What a new game starts with (v0.181.367)

The settings draft of `new-game` and of the New Roblox game page has AnimalUprising's automation without AU's own values: the Lead, helpers, lanes, the fast lane, the sprint lifecycle, the frontier hand-off, retry guidance and training capture. Foundry installs the kit's skills (`skills.install`). OpenCode sessions get the Studio MCP servers (`automation.opencode_mcp_studio`). The Quality tab's records are kept (`automation.quality_records`).

Off, as in AU's example: `studio_calls` (Foundry runs the Studio half of each gate by script; a Studio slot needs it) and `approval.visual_model` (a vision model approves pictures instead of the owner).

Both the command and the page list what is on and what is still to set: the place ids, the personas, the helpers' backend names, `fast_lane.tasks`.

From v0.181.373 a new game also starts with the switches that keep the work moving and honest. Each has its measure on Automation -> Quality and its section in COORDINATOR.md:

| Setting in `[automation]` | What it does |
| --- | --- |
| `merge_test_first` | A finished track is tested together with main before main moves. |
| `second_look` | A second reviewer judges every lowered test expectation. |
| `player_walk` | A model plays the game as a new player after every 25 sprints. `player_walk_reset` names the script that empties its profile (`tests/walk/ResetProfile.lua`). |
| `picture_review_ends` | Two fix rounds for pictures, then you answer yes or no. |
| `progress_limits` | A sprint stops when nothing moves, not when a counter runs out, and asks you. |
| `gate_faults` | A few red Studio rows run once more, unchanged, before anyone works on them. |
| `review_product_only`, `blind_review_percent` | A review sends back faults, not paperwork. 5 of 100 approvals are reviewed again, blind. |
| `replay_set` | Keeps past reviews with a known fault, to compare two personas before you change one. Nothing runs by itself. |
| `broken_lines` | Three changed lines of each finished sprint are broken in a copy, to see whether a fast test notices. |
| `split_sprints_above` | A sprint above about 1,000 source lines is split before it starts. |

### The first sprint queue (v0.181.371)

`new-game` and the New Roblox game page end with a prompt that has this game's values and the kit's sprint format. Put your design notes under it and give it to a coding session in the game's repo. The session writes `docs/SPRINTS.md` and `docs/MASTER_ORDER.md` on the branch `queue/first`. It starts nothing.

1. Read the draft.
2. Automation -> Repo changes -> Add change: kind `branch`, source `queue/first`. The coordinator lands it at a safe point.
3. Automation -> Queue: approve each sprint. A sprint nobody approved never runs.

### Games that exist already

What a new game starts with is for new games only. A game that is deployed already keeps its settings, also when a new workstation is enrolled for it. To switch the same things on there, change them in Automation -> Settings.

### The acceptance section of a plan (v0.181.380)

The coordinator reads a plan's acceptance lines from the section `## Acceptance`, `## Acceptance lines` or
`## Acceptance criteria`. A note in brackets after the heading is fine, as the kit's `plan_new.py` writes it:
`## Acceptance lines (each = one PASS:/FAIL: line in tests/checks/<id>_check.lua)`. Other words after it make
another section. The whole section is read, up to 8,000 characters and then up to a whole line; a longer one
gets a line in the prompt that says the rest is not read. From the lines a sprint gets:

- the acceptance part of the short spec in its prompt and in the review;
- one duty per item (a bullet with the lines that continue it, or a line of a section without bullets); the
  review settles an item that names no machine evidence;
- a required picture for each `.png`, `.jpg`, `.jpeg` or `.webp` file under `docs/evidence/<sprint>/` that a
  line names;
- the visual review, when a line says COMPLETE-PENDING-VISUAL-REVIEW.

Before v0.181.380 a heading with a note was not read, and such a sprint had none of these from its lines; and
only the first 3,000 characters of a section counted. A sprint that an earlier version started is read that way
for good, so its prompt, its tags and its duties stay what they were. That holds when it is opened again, as
long as something still says that it started (its duties in the ledger, a start time, an attempt or a session).

`plans_read_before.json` in the coordinator's state folder holds two lists: the sprints read as before, and the
sprints that v0.181.380 or a later version started. The coordinator puts a sprint on the second list right
before it writes the first thing of its start. A sprint that has started and is on neither list goes on the
first: that is looked at each time a coordinator starts (the service or a command) and before each step of a
sprint in work. So a sprint that an earlier version starts after a step back is read as that version read it.
(One case is not covered: this version was killed in the moment between listing a sprint and writing its
start, and the earlier version then started that very sprint.)

Do not delete or edit the file. With a new one, every sprint that has started is read as before, also those
that this version started. A file that cannot be read keeps the coordinator and its commands from starting,
with a message that says what to do. When it breaks while the coordinator runs, each sprint in work shows that
error at its next step and does not go on, and a session that is running is not watched until the file is
back. `plans_read_before.json.lock` beside it is only the lock of whoever writes the file; it holds nothing.

## Kit upkeep: kit status and kit upgrade (v0.181.334)

`.foundry/kit.lock` says which kit version the game has, the seed's options and values, and the
sha256 of every kit file as the kit wrote it. When a newer Foundry ships a newer kit:

```
python -m foundry_coordinator kit status --repo <the game's checkout>
python -m foundry_coordinator kit upgrade --repo <the game's checkout> [--queue <project>]
```

A game seeded from kit 1.1.0 or later also has `docs/runbooks/KIT_UPGRADE.md`, the same steps
for the game's owner.

`kit status` shows what an upgrade would do and writes nothing. `kit upgrade` compares, for each
file, the kit file the game got, the kit file now, and the file in the game at HEAD:

- The game never edited it: the new kit file is taken (changed, added or deleted).
- The game edited it and the kit changed it: it goes to a sprint, `KIT-<version>`. The sprint's
  block is added to `docs/SPRINTS.md`, its row to `docs/MASTER_ORDER.md` (NOT STARTED), and
  `docs/progress/KIT-<version>_UPGRADE.md` holds the kit's own change for each file: a diff from
  the kit file the game had to the new one. That older file comes from this Foundry checkout's
  git history. Without history, the notes hold the whole new file instead.
- The game edited it and only the kit's version line changed: that line is merged in (git
  merge-file) and the game's edits stay. A conflict makes it a sprint file instead.
- The game deleted it: it stays deleted, now and at later upgrades.
- A lock entry that is not a file the kit ships or shipped is ignored, never deleted (a lock in
  a game repo is not trusted to say what to delete).
- A file the seed's options left out (Rojo-only, the asset pack) is never added.

Everything goes on one branch, `kit/upgrade-<version>-<id>`, on top of HEAD. The working tree,
the index and the checked-out branch are not touched, and nothing is pushed. The branch lands as
a Repo change (Automation -> Repo changes must be on) at the next safe point, through the game's
own hooks. With `--queue <project>` the command queues it; the project's main checkout must be
the checkout it read. Without `--queue` it prints the `prep add` command.

The lock keeps each edited file's old hash as the base for its merge, and lists it under
`pending` with the new kit file's hash. When the sprint has brought a file's kit change in, it
sets the file's hash under `files` to the hash the notes give and removes the file from
`pending` when `pending` holds that same hash. Until then, a `kit upgrade` with the same
kit only says the files still wait. A later kit diffs from the base the lock still holds.

The upgrade stops, and writes nothing, when the game is on a newer kit than this Foundry ships,
when the lock cannot be read (a path that is not a plain repo path, a value with a quote or
control character, a non-number id or port, another kit's lock), or when the new kit needs a
value the lock does not have. If the Repo change fails to land, remove the failed entry (it holds
back the ones after it) and run `kit upgrade` again.

**From the router (v0.181.342).** The New Roblox game page shows a Kit row on each deployed
game's card: Check the kit runs `kit status` on the game's coordinator and shows its report;
Upgrade the kit runs `kit upgrade` there and queues its branch as a Repo change by the person who
clicked it (nothing is pushed; it lands at the next safe point). An operator session on the game may
use them (while users are on: the game's owner or an admin), only while a coordinator runs the
game; a game made without the kit says why. Upgrade the kit says why and queues nothing while the
checkout is not at the Repo changes' safe point (a sprint working in it, the game paused,
uncommitted changes), while HEAD has commits the remote does not have yet, or while an
earlier kit upgrade's Repo change is still pending or failed.

## Git hosting (project settings -> Git hosting)

Game repos are plain git. The coordinator and the installers never call a host's API. The router
calls the LAN git server's Forgejo API only to make a game's repo, its deploy key and its mirrors
(v0.181.333; docs/INSTALL_GIT_SERVER.md).

| Key | Meaning |
|---|---|
| `git_hosting` | `github`, `lan` or `both` (a primary plus a mirror the git server keeps). |
| `git_primary` | In `both` mode, the remote the coordinator pushes to. |
| `git_provider` | `github`, `forgejo` or `plain`. Help texts only. |
| `clone_url`, `push_url` | Where a new workstation clones from. Where pushes go, if somewhere else. The installer sets `remote.origin.pushurl`. |
| `repo_key_secret` | The deploy key or token, a secret-store name. |
| `ssh_host_key` | The server's ssh host keys, pinned: one line per key, as `ssh-keyscan` prints them (`host type key`). A bare `type key` line is for the ssh hosts of `clone_url` and `push_url`. The installer writes `~/.ssh/foundry-<id>-known_hosts` and uses `StrictHostKeyChecking=yes` for the clone and for the checkout's later pushes. With an https `clone_url`, only the pushes use ssh, so only they check it. |
| `web_url` | The repo's web page (http(s)). The Control Center links reviewed and head commits and Studio import branches to it, and the Automation page's Prep tab links landed prep commits (v0.181.341). |
| `push_chunk_mb` | -1 = `[automation] push_chunk_mb` (1500, for GitHub's 2 GB limit). 0 = never chunk. |
| `mirror_*` | The mirror in `both` mode. A record: nothing reads it. The git server keeps the mirror itself (Access -> Git servers -> Mirrors, or the New Roblox game page's GitHub mirror), and the coordinator never pushes to it. |

A closeout push refused for its size is chunked. The refusal patterns cover GitHub, Forgejo,
Gitea and a reverse proxy's body limit.

## The installer

A kit game's checkout has a `game.toml` with `[game] kit_version`. For such a game, the
workstation installer starts the project's settings from
`projects/roblox/project.example.toml`, with the `[roblox]` values copied from game.toml. Any
other project starts from the generic template, as before.
