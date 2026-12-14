# The Roblox kit

The kit is Foundry's starter for a new Roblox game. Source: the Roblox game factory plan,
sections 4, 7.1 and 12 (`docs/plans/ROBLOX_GAME_FACTORY_PLAN.md`). AnimalUprising does not use it.
AU keeps its own repo and its AU adapter shim.

## What is in it

| Path | What |
|---|---|
| `kits/roblox/kit.toml` | Kit name and version. File lists: `rojo_only` (Rojo games only), `asset_pack` (kept with `--assets on`), `verbatim` (copied byte for byte). |
| `kits/roblox/KIT_VERSION` | The kit version (1.0.0). |
| `kits/roblox/template/` | The game repo. Every file is neutral; the gate is green on day one with one sample service, one Lune spec, one Studio check and one regression row. |
| `kits/roblox/agent_config.template.jsonc` | The coding client's agent config (OpenCode or Kilo), with plain agent names. |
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

The owner makes the empty repo first: on GitHub, or (after phase 5b) on the LAN Forgejo. Then:

```
python -m foundry_coordinator new-game --id crashmageddon --name Crashmageddon \
    --repo https://github.com/<owner>/Crashmageddon.git --sync mcp_push \
    --client opencode --assets on
```

The seed then works in this order:

1. It clones the repo, or opens a local folder. It refuses a repo with commits on either side.
2. It renders the template.
3. It writes `.foundry/kit.lock`: the options and every file's sha256.
4. It commits `kit: initial v1.0.0`. The hooks run.
5. With `--push`, it pushes once, but only after you type `yes` (or pass `--yes`).
6. It writes `<profiles>/<id>/project.draft.toml`. Review the draft, rename it to
   `project.toml` (or paste it into Automation -> Settings) and deploy.

Options:

- `--sync rojo|mcp_push|manual`: how Studio gets the code.
- `--rojo-fallback`: keeps the Rojo pins in a non-Rojo game.
- `--assets on|off`: the asset pack and `[roblox] asset_pipeline`.
- `--client opencode|kilo`: the coding client.
- `--env-prefix`, `--package-name`, the experience ids and the ports.
- `--push-url`: when pushes go somewhere other than the clone URL.
- `--git-hosting github|lan|both`, `--git-provider github|forgejo|plain`, `--ssh-host-key`,
  `--web-url`: the Git hosting card in the draft.

No secret is read or written.

## Git hosting (project settings -> Git hosting)

Game repos are plain git. Nothing calls a host's API.

| Key | Meaning |
|---|---|
| `git_hosting` | `github`, `lan` or `both` (a primary plus a mirror the git server keeps). |
| `git_primary` | In `both` mode, the remote the coordinator pushes to. |
| `git_provider` | `github`, `forgejo` or `plain`. Help texts only. |
| `clone_url`, `push_url` | Where a new workstation clones from. Where pushes go, if somewhere else. The installer sets `remote.origin.pushurl`. |
| `repo_key_secret` | The deploy key or token, a secret-store name. |
| `ssh_host_key` | The server's ssh host keys, pinned: one line per key, as `ssh-keyscan` prints them (`host type key`). A bare `type key` line is for the ssh hosts of `clone_url` and `push_url`. The installer writes `~/.ssh/foundry-<id>-known_hosts` and uses `StrictHostKeyChecking=yes` for the clone and for the checkout's later pushes. With an https `clone_url`, only the pushes use ssh, so only they check it. |
| `web_url` | The repo's web page. Nothing links to it yet. |
| `push_chunk_mb` | -1 = `[automation] push_chunk_mb` (1500, for GitHub's 2 GB limit). 0 = never chunk. |
| `mirror_*` | The mirror in `both` mode. A record until phase 5b sets mirrors up on the git server. |

A closeout push refused for its size is chunked. The refusal patterns cover GitHub, Forgejo,
Gitea and a reverse proxy's body limit.

## The installer

A kit game's checkout has a `game.toml` with `[game] kit_version`. For such a game, the
workstation installer starts the project's settings from
`projects/roblox/project.example.toml`, with the `[roblox]` values copied from game.toml. Any
other project starts from the generic template, as before.
