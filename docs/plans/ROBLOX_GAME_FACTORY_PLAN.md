# Roblox game factory: one Foundry, many Roblox games, more than one user

**Status:** PLAN ONLY, revision 2, 2026-12-13. Nothing is built. Victor answered D1-D11 on
2026-12-13 and added multi-user and "Rojo optional" (section 1). The new open questions are D12-D28
in section 16.
**Base:** Foundry-Router v0.181.303. AnimalUprising (AU) at `C:/Roblox/AnimalUprising` was read, not changed.
**Games:** AU (owner testing and fixes, this workstation), Crashmageddon (new, Victor's, workstation 2),
and a game of Victor's son (new user, his own PC).

---

## 0. In short

- Everything built for AU becomes the default for every Roblox game. Several Roblox games, owned by
  more than one user, run from one Foundry router at the same time.
- Foundry already runs several projects (round robin, per-project records, per-project settings,
  per-project enrollment, Inbox across projects). What it lacks: a game-neutral Roblox adapter and
  starter template, a way to share slots and agents between coordinators, users, and a complete
  Rojo-free path.
- Three layers, unchanged from revision 1:
  1. **Foundry core** (game-agnostic): router, coordinator engine, client, slot machinery, lanes,
     Lead, control center, training, Distributed Foundry.
  2. **Roblox kit** (every Roblox game): the `roblox` adapter and Studio gate, the `[roblox]` settings
     table, Roblox skills, the slot image, and the **starter game template** `kits/roblox/template/`
     (D1).
  3. **Game content**: each game's design, sprints, code, assets, suite rows and its own rules (D8).
- **No shortcut (D2).** Crashmageddon starts on the real `roblox` adapter, not an alias over AU's.
  So the kit comes first (phase 1). Next come the two things two coordinators need to share a router
  safely (phase 2): **slots assigned per project from the UI, in any split** (D3), and **agents
  assigned per project or per user by the router, by backend and count** (D5).
- **Crashmageddon starts after phases 1 and 2** plus Victor's owner steps. Its asset pipeline is on
  from the start (D10), it uses OpenCode only (D9), its experiences sit under Victor's account (D7),
  and the Sprint Manager drafts its first queue for Victor to approve (D11).
- **The son's game starts after phases 4 and 5.** Phase 4 adds users: a user is an API key plus a
  router login, Victor stays admin, and each user sees only their own projects and data. Phase 5
  finishes the Rojo-free path: slots without Rojo, importing a game that lives only in Studio, and
  never overwriting a hand edit made in Studio.
- **One workstation installer for Windows and Linux (D4, phase 3)**, like the slot installer. A
  Linux workstation has no Studio: its Studio checks go to slots, and timing-sensitive work waits
  for a Windows machine.
- **AU stays safe.** Golden tests prove AU's prompts and checks do not change. Old module paths and
  `[animaluprising]` keep working. Deploys happen only in a sprint gap after the Lead check. AU
  moves onto the kit last (phase 7), only through AU sprints Victor approves after owner testing.

---

## 1. What Victor asked for

**First message (2026-12-13):**
1. Nothing AU-specific: all AU work (automation, development flow, gates, rules, Lead and watch
   duties, asset pipeline) becomes the default for every Roblox game.
2. Several Roblox projects managed at the same time from one Foundry.
3. AU stays in owner testing and fixes on THIS workstation, where Victor works as the Roblox developer.
4. Crashmageddon starts coding at the same time, probably on a SECOND workstation that gets the slots.

**His answers (2026-12-13, see section 16 for the full table):** template inside Foundry; wait for
the real kit; slots assignable per project in any split, also to another user's project; one easy
installer for Windows or Linux that works with several clients and users; agents assigned per
project or per user from the router, by backend and count; Crashmageddon under his personal
account; kit core rules plus each game's own; OpenCode only as a per-project setting; asset
pipeline on from the start; the Sprint Manager drafts the first queue.

**New requirements:**
5. **Several users.** His son is also making a Roblox game.
   - A user is an API key plus a router login. Victor is admin and manages users.
   - A non-admin user sees only their own projects. They use the control center and coordinator
     for those projects, and install workstations and slots for them.
   - Victor gives slots and agents (backend and count) to the son's projects and user.
   - Projects, secrets, sessions, training data and logs are not visible across users.
     Router admin and security settings stay admin-only.
6. **Rojo optional, with a fully automated alternative.** The son does not use Rojo. The gates,
   tests, Lune specs, Studio gate and slot flow must work end to end without it, and the template
   must support a game with no Rojo.

---

## 2. What exists today (checked in the code)

| Fact | Where |
|---|---|
| The coordinator loads every `<id>/project.toml`; projects take turns; every row carries its project id; cross-project mix-ups are refused | `profile.py:449`, `cli.py:619`, `docs/COORDINATOR.md:248-256` |
| Adapter picked by import path; none = `GenericAdapter` | `profile.py:390`, `adapters/__init__.py:30` |
| One versioned settings document per project on the router (drafts, revisions, audit, all keyed by project, with an `actor` column) | `automation_store.py:32-46, 404` |
| Slots are entries `settings.slots.<id>` in ONE project's document; validation stops two slots on one container only inside a project; `machines` rows carry one `project` | `automation_store.py:296-334`, `schema.py:655-768`, `machines.py:71-76, 725-783` |
| The `slot:<id>` lock is a row in each coordinator's own SQLite; host markers (`.slot.lock`, `slot-busy.gate.*`) guard image switches only, not gates between coordinators | `slots.py:59, 169, 343-474`, `store.py:633-655` |
| Moving a slot to another project: none (delete, then add again). A track moves between slots of one project with `set-slot` | `machines.py:1117-1135`, `tracks/manager.py:936-979` |
| Claude, GPU, Blender and Studio capacity are lock rows in each coordinator (`[resources] claude_agents`, `_over`, `claude_usage_pct`, `claude_personas`, `local_streams`); no router-side seats | `tracks/resources.py:36-108`, `schema.py:1449-1463` |
| The coordinator reads Claude usage from the router every 120 s (`/v1/foundry/helpers/admission`), per account, highest window | `engine.py:8041-8097`, `facade/work_api.py:251` |
| The router's budget ledger already limits per backend (`helpers_allowed`) and by rules with `max_concurrent` / `max_active` per client, project, account, persona, role | `docs/BUDGETS.md:21-57, 112-134` |
| No users or roles. Keys are `clients:` entries in `config.yaml` (hashed) with scopes, `projects` (empty = all), `personas`, `slots`, `secret_names` | `config.py:809-850`, `client_keys.py:28-52`, `client_auth.py:142-311` |
| The main web UI `/ui` keeps an admin key in `localStorage`; `/admin/*` is open to anyone on the network unless `client_auth.protect_admin` is on (off by default) | `ui/static/index.html:1070-1093`, `config.py:893`, `client_auth.py:261-265` |
| The control center already signs in with an operator key, keeps a cookie session (HttpOnly, SameSite=Strict, CSRF) and filters reads by the key's projects | `control_api.py:48-451`, `control_center.py:2903-2918` |
| Per-project filtering also exists for coordinator config pulls, the work API and secret pulls; `/admin/api/*` (projects, training, usage) is not filtered | `automation_api.py:97-99, 314-321`, `facade/work_api.py:73-170`, `ui/routes.py:1543-1952, 3672` |
| Data owner tags: chat threads have `actor` (already filtered); `cc_sessions`, `training_episodes` have `project_id` only; `request_log`, `usage_events`, `capture_records` have `client_id` + `project_id`; `event_log`, `claude_usage_log` have neither | `chat_engine.py:87-95, 422`, `control_center.py:62-75`, `schema.sql:222-754`, `db.py:584, 634` |
| Secrets: groups `shared` and one per project; a key reads a project group only if the project is in its `projects` | `docs/SECRETS_STORE.md:29-36`, `secret_store.py:120-133` |
| `/mcp` (Foundry-MCP aggregator) skips client auth and uses one global token | `client_auth.py:104-105` |
| The router binds `0.0.0.0:11435`; no LAN or IP check; plain HTTP; an optional HTTPS listener (self-signed, pinned) on 11436 | `config.py:55-61, 858-863`, `tls.py` |
| Workstation installers for both OSes with one component manifest (Windows and Linux recipes for every component), the Setup wizard (exe / AppImage), enrollment codes per project; a second code ADDS a project | `install/workstation.ps1`, `install/workstation.sh`, `install/components.toml:49-504`, `machines.py:790-858` |
| The client is single-instance with fixed ports (API 47811, Kilo 4096); one client runs every profile on the machine | `foundry_client/__main__.py:79`, `config.py:39, 98`, `components.py:386` |
| `studio_sync` = rojo, mcp_push or manual (v0.181.299). mcp_push pushes HEAD's scripts into the workstation's Studio through the official MCP, mapped by `default.project.json` | `studio_gate.py:1392-2073`, `docs/RELEASE_NOTES.md` v0.181.299 |
| Slots always run their own Rojo, whatever the setting | `entrypoint.sh:115-127`, `adapter.py:2694-2700`, `docs/STUDIO_GATE.md:149` |
| `workstation_only_sprints` is enforced only for slot-bound tracks and auto-fill; nothing stops a main sprint going to `main_slot` | `tracks/manager.py:902-916`, `slotfill.py:23` |

---

## 3. The three layers

### 3.1 Foundry core (game-agnostic)

Router, personas, routes, backends, secrets, training store, users (new). Coordinator engine,
queue, lanes, tracks, Lead and watch duties, auto-heal, budgets, decisions, publish. Foundry Client,
installers, self-update, Fleet. Slot machinery. Distributed Foundry lanes. Control center and admin
UI. `GenericAdapter`.

Core fixes this plan needs (AU names inside core code), all in phase 1:
- `memory/manager.py:35` commits with `AU_ALLOW_SCOPE`: take it from `adapter.commit_env`.
- `helpers.py:357,374` default agents `au-helper`, `au-planner`, `au-review`, ...: from the
  project's `agent_prefix` (default plain names; AU keeps `au-`).
- `builder.py`, `kilo_config.py:168`, `services.py:589`, `skills_preload.py:66`: `au-builder`,
  `au-blender-asset`, AU prompt text and `C:/Roblox/_secrets` move into `[builder]` settings with
  AU's values in AU's profile.
- `adapters/project.py:463` `studio_sync_for()`: a generic hook the kit adapter fills.
- `profiles.py:45` preset `animaluprising-kilo`: renamed `kilo-default`, old id kept as an alias.
- `db.py` seeded persona text naming `au-review`: plain `review` (text only; persona ids unchanged).

### 3.2 Roblox kit

**Inside Foundry** (new package `foundry_coordinator/projects/roblox/`, moved out of the AU package):

| Piece | From today | Notes |
|---|---|---|
| `RobloxGameAdapter` | `animaluprising/adapter.py` (3,605 lines) | AU constants become settings (3.4) |
| `studio_gate` runner | `animaluprising/studio_gate.py` (6,258 lines) | devices, run-last suites, evidence folder, env prefix from the game |
| `lune_cache`, `kilo_checkpoint`, `closeout_template`, `review_sheet`, `reference_render` | same folder | names only |
| `studio_calls.py`, `slots.py`, `slot_blender.py`, `build_rerun.py` | already outside | drop the AU defaults (mirror name, `au_push_url`, `/work/AnimalUprising`) |
| `foundry_automation/studio_sync.py`, `role_rules.py` Studio lists, `service_map.py` Rojo row, `autoheal.py` Rojo signatures, `profile_drift.py` Rojo row | already outside | read `[roblox]`, fall back to `[animaluprising]` |
| `foundry_client/doctor.py`, `resources.py`, `lane.py` | already outside | any Roblox project, `studio_gate` in any package, `<PREFIX>_LUNE_*` |
| `foundry_training/adapters/gate.py` | already outside | verdict path from settings |
| `contrib/skills/roblox-*` (27 skills) | already generic | plus generic `roblox-fast-lane`, `roblox-runtime-gate`, `roblox-sprint-resume`, `roblox-blender-asset` (phase 1, since Crashmageddon needs them) |
| `contrib/studio-slot/*`, `install/slot.ps1`, `install/junction/` | already outside | `AU_*` env becomes `GAME_*`; `SLOT_GAME` and `SLOT_PROJECT` required; never-publish ids from router settings only |
| `[roblox]` settings table | `[animaluprising]` | see 3.4 |
| `projects/roblox/project.example.toml` | AU's profile minus AU values | what the installer copies for a new Roblox game |
| **Starter game template** `kits/roblox/template/` | cut from AU's tooling (section 4) | copied into a new game repo |

### 3.3 Game content (AU here)

The AU repo's game: `src/` gameplay (most of 669 files), `assets/` (about 8,500 files), design,
content, localization, `MASTER_ORDER.md`, `SPRINTS*.md`, `docs/progress`, `docs/evidence`,
`docs/memory`, the 439 Lune specs and 370 Studio checks, the rows of `tests/RegressionIndex.lua`
(1.2 MB), the AU data in `GateRunner.lua` (`EXPECTED_BOOT`, `MOUNTED_TESTS`), about 140 Blender
builders and 85 palettes, face texture scripts, `release/require_allow.json`, the AU universe and
place ids, the 731 asset ids.

On the Foundry side: `projects/animaluprising/` shrinks to
`class AnimalUprisingAdapter(RobloxGameAdapter)` with AU's values (AU device names, `S46` last,
`UI-v3` folder, `require_rule_amendment`, the `review_evidence_item_chars` / `review_suite_lines`
keys), `RULE_AMENDMENT.md`, the `au-*` skills that stay AU (`au-ui-v3`, `au-roblox-world-building`,
AU parts of `au-blender-asset`), AU's `project.example.toml` and `queue.example.md`,
`contrib/coordinator-pilot/` (an AU pilot), `tools/migrate_au_watcher.py` (one-off; delete),
`docs/STUDIO_GATE.md` AU parts, `docs/UI_SPRINT_MODEL_POLICY.md`, `docs/plans/AU_UI_REWORK_PLAN.md`,
`reports/ASSET_PIPELINE_REVIEW_2026-11.md`.

Every AU-mentioning file is placed in Appendix A (Foundry) and Appendix B (AU repo).

### 3.4 Settings: `[roblox]` and the game file

`[roblox]` (new schema table, one per project; every key gets a UI control and a config POST
allow-list entry):

| Key | Today | Default for a new game |
|---|---|---|
| `studio_sync`, `infra_checks`, `lune`, `lune_reuse`, `lune_timeout_s`, `lune_workers`, `stylua`, `python`, `live_test_sources`, `intermediate_outputs`, `runtime_fingerprint` | `[animaluprising]` | same defaults, except `studio_sync`: chosen at seed time (D26) |
| `env_prefix` | `AU` hardcoded | `GAME` (AU sets `AU`) |
| `devices` | `AU_1920x1080`, ... in `studio_gate.py:90` | `GAME_1920x1080`, ... same sizes |
| `run_last_suites` | `{"S46"}` | `[]` |
| `evidence_folder` | `docs/evidence/UI-v3/{task}` | `docs/evidence/{task}` |
| `lock_dir` | `AU_LOCK_DIR` or `C:/Roblox/_scratch` | `<scratch>/<project id>` |
| `secrets_dir_deny` | `C:/Roblox/_secrets/*` | `<scratch root>/_secrets/*` |
| `agent_prefix` | `au-` everywhere | `""` |
| `rojo_port` | 34872 in the game files | 34872 (ignored when `studio_sync` is not `rojo`) |
| `push_bridge_port` | 34873 in `studio_gate.py` | 34873 (another value if two games share a machine) |
| `asset_pipeline` | AU-only Blender pool, Media_Gen and asset judge settings | on or off per game (Crashmageddon: on, D10) |
| `test_universe_id`, `test_place_id`, `live_universe_id`, `never_publish_place_ids` | AU files and slot settings | from the new-game step |

AU keeps `[animaluprising]`: the loader reads it as `[roblox]` for AU (schema alias, shown once in
the UI as "Roblox game"). Only `require_rule_amendment`, `review_evidence_item_chars` and
`review_suite_lines` stay in an AU table, because they are about AU's AGENT_RULES.md.

The coding client is already per project (`[client] kind = "opencode"`, `profile.py:233, 394`). D9
needs only the seed and the example profile to set it; no new key.

In the game repo, a small `game.toml` (template file) holds the game's identity for its own tools:
name, `env_prefix`, universe and place ids, `studio_sync`, Rojo port, kit version. Tools read it
instead of hardcoding AU's ids. Secrets stay out of it (the Open Cloud key is a secret-store name).

---

## 4. The starter game template (`kits/roblox/template/`, D1)

Cut from AU by reading only. Every file below is copied, stripped of AU names and ids, and given a
neutral sample so the gate is green on day one (one sample service, one Lune spec, one Studio check,
one regression row).

| Area | Files | Change from AU |
|---|---|---|
| Toolchain | `rokit.toml` (wally 0.3.2, selene 0.33.0, stylua 2.6.0, lune 0.11.2; rojo 7.7.1 only in a Rojo game), `selene.toml`, `stylua.toml`, `.gitattributes`, `.vscode/settings.json` | pins kept; Foundry's `install/pins.env` test checks they agree |
| Packages | `wally.toml` (empty list; React and ProfileService offered as options) | neutral package name |
| Project map | `default.project.json`, `release.project.json` | kept in EVERY game, Rojo or not: mcp_push, the Lune loader, GateRunner and `gate.ps1` all read it as the file-to-instance map (section 11). Tree kept (Shared, TestLib, Assets, Packages, Server, Client, First, Checks); AU mounts removed; name from `game.toml` |
| Identity | `game.toml` | new |
| Gate | `tools/gate.ps1`, `tools/hash_fnv.ps1/.py`, `tests/GateRunner.lua`, empty `tests/RegressionIndex.lua` | `EXPECTED_BOOT` and `MOUNTED_TESTS` move to a data file; "Cline" and AU section numbers dropped |
| Tests | `tests/lune/run.luau`, `lib/T.luau`, `lib/Loader.luau`, `lib/ServiceHarness.luau`, `tests/lib/{StoryHarness,VisHarness,VisDiff,UiLayoutCheck}.lua`, `tests/checks/`, `docs/playbooks/templates/check_template.lua` | `AU_` env prefix from `game.toml` |
| Guard | `tools/hooks/{pre-commit,commit-msg,precommit_check.py}`, `tools/guard/{run,outline,eol,checkpoint,done_check,plan_new,guardlib}.py`, `tools/coord/lock.py` | `AU_ALLOW_*` becomes `<PREFIX>_ALLOW_*`; lock dir per project; `apply_rules.py` not copied |
| Capture | `tools/capture-window.ps1`, `capwin-lib.ps1`, `capwin_smoke.ps1`, `capture_studio.ps1`, `ScrollSweep.lua`, `capwin.config.json` (sample) | display settings per machine |
| Release | `tools/release/BuildCheck.luau`, `check_build.luau`, empty `require_allow.json` | the build check needs a place built from `release.project.json`; a no-Rojo game gets the build from Studio instead (section 11, gap R5) |
| Cloud | `tools/assets/roblox_cloud.py` | ids from `game.toml`; key from the secret store; `--yes-victor-approved` becomes `--yes-owner-approved` |
| Runtime code | `src/server/ServiceLoader.lua`, `Runtime.server.lua`, `src/client/ControllerLoader.lua`, `Runtime.client.lua`, `src/shared/Net/Net.lua`, core `src/shared/Util/*` (Signal, Trove, Timer, TableUtil, Rng, Environment, SettingsStore) | an empty `Remotes.lua`; `Config/Environment.lua` reads ids from config |
| Rules (D8) | `AGENT_RULES.md` = kit core (sections 1-14, 16, 18, 20, 21, 24, 27, 30, 32, 34, the Blender and visual sections) with the coordinator amendment (§1a) applied; `docs/rules/SESSION_CORE.md`; `docs/rules/FAST_LANE_RULES.md`; `docs/rules/GAME_RULES.md` (empty, the game's own rules on top) | paths, ids and "Victor" become settings or "the owner"; Rojo lines only in a Rojo game |
| Docs | `docs/ARCHITECTURE.md` skeleton, `PIPELINE_RUNBOOK.md`, `COORDINATOR_GUIDE.md`, `VISUAL_FEEDBACK_RULE.md`, playbooks PB1/PB2/PB5/PB9 and templates, runbooks (test experience, update, rollback, restore, live switches), a "Studio sync" page per mode | AU history removed |
| Folders | `docs/progress/` with `STATE.md` and `_SUMMARY_TEMPLATE.md`, `docs/memory/`, `docs/evidence/`, `MASTER_ORDER.md` (empty table), `.gitignore` (generic lines only) | |
| Agent config | `kilo.jsonc` and `opencode.jsonc` are NOT committed (Foundry writes them). The kit keeps a template Foundry renders: provider = this router, personas, the two Studio MCP servers at the pinned version, the Studio script-write denies, skill allow-list, agents named from `agent_prefix`. `.kilo/rules/` and `.opencode/` rule pointers are committed | |
| Asset pack (D10: in v1) | `tools/blender/{_bl,envkit,rig_common,rig_quadruped,r15_fit,retarget_r15,export_fbx,export_clip_json,mesh_report,render_views,ref_setup,ref_iou,palette_remap,pack_images,calibrate_export}.py`, `fbx_settings*.json`, `r15/`; 2D/audio tools; asset ledger tools with neutral wording; `docs/ASSET_PIPELINE.md` | on when `[roblox] asset_pipeline` is on |

**Seed choices.** The seed asks for `studio_sync` (rojo, mcp_push or manual). A non-Rojo game gets
no rojo pin, no Rojo plugin step, no `rojo=` preflight endpoint and the client's Rojo component
off. The project map file stays.

**Kit version.** The template writes `.foundry/kit.lock`: kit version plus a hash of every kit file. A
later `kit upgrade` (phase 6) offers a prep-queue change for kit files the game never edited, and a
sprint for the ones it did.

---

## 5. The generic `roblox` adapter (phase 1, the real one: D2)

1. Move the code of `projects/animaluprising/{adapter,studio_gate,lune_cache,kilo_checkpoint,closeout_template,review_sheet,reference_render}.py`
   into `projects/roblox/`. Class `RobloxGameAdapter`.
2. Read every AU constant from `[roblox]` (3.4), with AU's value as AU's default.
3. `projects/animaluprising/adapter.py` becomes a subclass with AU's values. The old module paths
   stay importable (shim modules), because live profiles, slot commands and `pkill` patterns use them:
   `projects.animaluprising.adapter:AnimalUprisingAdapter`, `projects.animaluprising.studio_gate`.
4. `schema.py` defaults for `gate_module` and `runner_module` move to `projects.roblox.studio_gate`.
   AU's deployed settings keep their explicit value until AU moves (phase 7).
5. `resources.py:78` matches `studio_gate` in any package. `slots.py:816` kills both names.
6. `game_repo_name()` stays `AnimalUprising` for AU (slots already have that mirror); every other
   project uses its id. `au_push_url` gains the name `game_push_url`; the old key is still read.
7. **Golden tests first.** Before any code moves, record AU's adapter outputs on fixed fixtures
   (section 12). The move must keep them byte-identical. This is the only thing that makes the
   move safe while AU is in owner testing.
8. The template is the second fixture: the adapter's dry runs, the host gate half and the Lune
   runner run against a freshly seeded template in a test.

---

## 6. Per-project settings in the UI

- Automation → Settings already has a project picker and builds forms from the schema (memory
  note *project-settings-ui-is-schema-driven*). The `[roblox]` table appears there. Every key gets
  a UI control and a config POST allow-list entry (memory notes *everything-configurable-in-ui*,
  *config-post-allowlist*).
- Schema fields get an **`admin_only`** flag (phase 4). A non-admin owner sees them read-only.
  Admin-only fields: `slots.*`, agent assignments, allowed personas and backends, router endpoints,
  never-publish ids and the publish mode (D17).
- A short **Game** card on top of each Roblox project: owner (user), name, kit version, TEST/LIVE
  ids, studio sync mode, active workstation, slots, agent assignment, asset pipeline on/off.
- The control center gets a game chip (and an owner chip for the admin) on every session and queue row.

---

## 7. Creating a new game

### 7.1 Crashmageddon (phase 1 tools, by an admin)

1. Victor: create an empty GitHub repo `Vipast82/Crashmageddon`, a TEST and a LIVE experience under
   his personal account (D7), and give the slots' Roblox account edit access to the TEST place.
   (Owner step.)
2. Victor: put the repo deploy key and the Open Cloud key in Access → Secrets, group `crashmageddon`.
   (Owner step.)
3. Seed: `python -m foundry_coordinator new-game --id crashmageddon --repo <url> --sync <mode>
   --client opencode --assets on` copies `kits/roblox/template/`, fills `game.toml`, commits
   `kit: initial v<kit>` and pushes once, after an explicit OK in the command. It never writes into
   a repo that already has commits.
4. The same command creates the project's first settings draft from
   `projects/roblox/project.example.toml` (client = OpenCode, personas, `[roblox]` values,
   `[publish] mode = "push"`, asset pipeline on). Victor reviews and deploys it.
5. Access → Machines: add workstation 2 for `crashmageddon`, run the installer (section 9).
   Assign slots and agents (sections 8.2, 8.3).
6. The Sprint Manager drafts the first queue from Victor's design notes; Victor approves (D11).

### 7.2 The New Roblox game page (phase 4)

Setup → Projects → **New Roblox game** (admin): owner (user), id, display name, repo URL (empty or
existing), studio sync mode, "game lives in Studio only" (runs the import, section 11), coding
client, personas, TEST/LIVE ids, secret names, slots, agents. It does 7.1 steps 3-5 and shows the
enrollment code and install command for the owner. Whether users may create their own projects is
D18.

---

## 8. Several games at once

### 8.1 Who owns what

| Thing | AU (Victor) | Crashmageddon (Victor) | Son's game (son) |
|---|---|---|---|
| Router | one router at 192.168.0.112, LAN only | same | same (D13: how his PC reaches it) |
| Coordinator | this workstation | workstation 2 | son's PC |
| Coding client | Kilo (as today), port 4096 | OpenCode, 4120 (D9) | his choice, per project |
| Studio | Victor's Studio here: owner testing, fixes, main-line gates under `studio-reserve` | workstation 2's Studio if Windows; slots only if Linux (D27) | his own Studio (Windows) |
| Studio sync | rojo (as today) | rojo or mcp_push (D26) | mcp_push or manual |
| Slots | assigned in the UI, for example 1 | for example 2 | Victor assigns (D3) |
| Agents | for example 1 Claude (cleanup) | for example 3 Claude | for example 2 local, per user |
| Studio lock, Rojo / bridge ports | this machine, as today | its own machine | its own machine |
| Media_Gen, router helpers | shared, tagged by project | same | same, tagged by project and user |
| Lead and watch duties | AU's coordinator | Crashmageddon's coordinator | his coordinator; his Inbox |

Each project keeps exactly one active workstation (`machines.py:282`).

### 8.2 Slots: assigned per project, any split (D3, phase 2)

**Rule:** a slot belongs to exactly one project at a time. Two coordinators never use one slot at
once, because the `slot:<id>` lock lives in each coordinator's own store and the host does not stop
gates from two coordinators. Every split works because each slot is exclusive.

**The router keeps the slot pool.** Slots stay `machines` rows of kind slot (owner user, host,
container), and `assigned_project` becomes changeable. The project document still holds the slot's
settings while it is assigned, so the coordinators keep reading slots exactly as today.

**Access → Machines → Slots (admin):** one row per slot with owner, assigned project, state
(free, bound to track X, gate running, reseeding, error) and an **Assign to** menu listing every
project of every user.

**Moving a slot from project A to project B:**
1. The router sends a `slot_release` order to A's coordinator (orders already exist,
   `control_center.py:232`).
2. A's coordinator refuses while a sprint holds `slot:<id>`, a gate runs, or a track with
   unfinished work is bound to it. An idle bound track is unbound and keeps its queue on the main
   line or another of A's slots. Then A drops the slot from its set and acknowledges.
3. The router moves `slots.<id>` from A's document to B's in one audited step (two revisions),
   rewrites the derived fields for B (repo path, `game_push_url`, TEST place and universe,
   never-publish ids, `SLOT_PROJECT`), and narrows the slot key to B's secret group (the slot can
   no longer read A's secrets).
4. Reseed (`foundry-slot.sh reseed`, driven by B's coordinator over ssh): create B's game mirror
   on the host, clone the checkout, seed Rojo (until phase 5 adds slot mcp_push), open B's TEST
   place in the slot's Studio, run the slot doctor (place opens, MCP connects, HTTP requests on).
5. The slot shows **ready for B**. A failure leaves it unassigned with the doctor's reason.

If A's coordinator is offline, the admin may force the move only when the host markers show the
slot idle (D22).

**Defence in depth:** the slot's env carries `SLOT_PROJECT`; slot scripts and the gate marker refuse
a command for another project. The slot host keeps each game's mirror in its own folder.

**Cross-user:** assigning Victor's slot to the son's project works the same way. The son's coordinator
drives it; it reads only the son's secret group; the son sees the slot as "assigned by admin" and
cannot reassign it. A slot the son installs on his own hardware is owned by him (D23 covers the
Roblox account).

**Limits stay:** no frame timing work and no 2-player tests where memory is short (memory note
*slots-no-timing-work*). Every TEST place a slot opens must give the slots' Roblox account edit
access.

### 8.3 Agents: assigned per project or per user by the router (D5, D6, phase 2)

This replaces the fixed day-one split and the per-coordinator `claude_*` caps as the deciding limit.

**Access → Agents (admin):** a table of assignments. Each row has:
- an owner: a project, or a user (all of that user's projects together);
- a backend group: Claude, GPT, local (Strata), a user's own local backend, OpenRouter (groups are
  lists of backends, editable);
- a count;
- an optional lower count while the account's usage is over a percentage (today's 75 % rule).

Example: AU 1 Claude, Crashmageddon 3 Claude, son (user) 2 local. The page shows each group's
capacity (for local backends, their streams: Strata `helpers_allowed + 1`) and warns when the
assignments add up to more.

**How it is enforced:**
- **Lease before start.** Before a coordinator starts an implementer session it asks the router:
  `POST /v1/foundry/agents/lease {project, role, persona, session}`. The router finds the matching
  assignment (project row first, then the user row) and the persona's group. It grants a lease if
  the active leases are under the count, else answers "wait" with the holder list. The lease is
  renewed with the session heartbeat and freed at session end; an expired lease (coordinator gone)
  frees itself. The coordinator keeps the sprint queued while it waits, as it does today at its
  own cap.
- **Backstop.** The router writes a budget rule per assignment (`match.project` or the user's keys,
  `max_active`, `active_by: session`), so a coordinator that skips the lease is still held.
- **Backends outside the assignment are closed.** A user's or project's calls can never fall back
  to a backend group it has no assignment for. The router skips those models in the persona's chain
  (D20). Example: the son's local-only sessions never reach Claude.
- Lead, reviewer and helper calls are not agents and are not counted (as today); backend stream
  limits and budget rules still bound them (D21).
- `[resources] claude_agents` and friends stay as a local ceiling only. With the router assignment
  on, the project settings page shows "decided by the router" next to them. `max_agents`
  (parallel tracks) stays per coordinator.
- **Off by default.** The switch `agents.enforce` ships off; coordinators keep today's local caps
  until Victor fills the table and turns it on. Turning it on with no row for a project gives that
  project 0 agents, and the page says so before saving.

Every new setting (the assignments, groups, `agents.enforce`, lease timeouts) gets a UI control and
a config POST allow-list entry.

### 8.4 Ports and Studio per machine

- Separate machines: all defaults work as they are (Kilo 4096, OpenCode 4120, Rojo 34872, push
  bridge 34873, client API 47811).
- Two games on ONE machine: one Kilo or OpenCode server serves both folders; each game needs its own
  Rojo and bridge port and lock dir (`[roblox] rojo_port`, `push_bridge_port`, `lock_dir`). One
  Studio per machine: the gate talks to one Studio.
- Two USERS on one machine: section 9.3 (D28).

### 8.5 The control center with several games and users

Each coordinator already reports under its project id, and the control center already filters by
the signed-in key's projects. Changes (phase 2 for games, phase 4 for users):
- **All games** in the project picker. Live shows sessions of every game the viewer may see, each
  with a game chip. Queue shows one lane set per game, side by side. Inbox already covers every
  project.
- The header status sentence names each game ("AU: 1 sprint, owner testing; Crashmageddon: 3 running").
- Every action goes through the right project's endpoints; a drag never moves work between games.
- A non-admin sees only their own games; the admin also gets an owner filter.
- Phone: the game chip in each row; the picker in More.

---

## 9. The workstation installer: Windows and Linux (D4, phase 3)

### 9.1 What exists

`install/workstation.ps1` and `install/workstation.sh` enrol, install Foundry at the router's
version, clone the game, write `client.toml`, `project.toml` and the client config, and run
`foundry-client provision` from one manifest (`install/components.toml`, a Windows and a Linux recipe
for every component). The Setup wizard (exe / AppImage) does the same with a GUI, and uninstall
removes only what Foundry installed (v0.181.300). Crashmageddon's workstation 2 can be installed
with this today.

### 9.2 What phase 3 adds

1. **One command per OS, like the slot CLI**: `foundry-workstation install | update | repair |
   status | --uninstall` (`.ps1` on Windows, `.sh` on Linux) around the existing provision engine,
   so the son runs one thing. The GUI stays the easy path.
2. **A project from the kit**: a project created as Roblox gets `projects/roblox/project.example.toml`
   (today any game without its own example gets the generic `_template`).
3. **Components follow the project**: OpenCode or Kilo from `[client] kind`; Rojo and its plugin
   only when `studio_sync = "rojo"`; Blender and the Media_Gen client when the asset pipeline is on;
   no `rojo=` preflight endpoint in a non-Rojo game.
4. **Ports picked, not fixed**: the client, Kilo/OpenCode, Rojo and the push bridge take the next
   free port when the default is taken, and record it in `client.toml`.
5. **Non-admin enrollment** (with phase 4): a user makes an enrollment code for their own project
   on their own Access → Machines page and runs the installer on their own PC. The keys it creates
   belong to that user and are limited to their projects.
6. **Linux has no Studio.** The installer detects this and sets the project's `[studio] main_slot`
   requirement:
   - the project must have at least one slot assigned, and every Studio check of a main sprint
     runs there;
   - sprints that need a real screen or timing (`workstation_only_sprints`, VFX timing, owner
     playtests) are held with the reason "needs a Windows Studio" in the Inbox. Today nothing
     stops them going to `main_slot`; phase 3 adds that refusal;
   - owner Studio reserve and capture tools do not apply;
   - Lune, selene, stylua, the host gate half, Blender and Media_Gen work as on Windows.

### 9.3 Several clients and users

- **One user per machine (supported):** each user's PC has its own client and coordinator with
  that user's keys. One client already runs every project of its user (`--profiles`).
- **One client for two users: not allowed.** Keys belong to one user.
- **Two users on one machine, each with an OS account:** this needs the client to be single-instance
  per OS user (not per machine) plus the picked ports above. One Studio at a time per machine still
  applies. Planned only if D28 says it is needed.

---

## 10. Users (phase 4)

### 10.1 The model

- **User:** name, role (`admin` or `user`), a login (username and password, scrypt hash), enabled,
  and one or more API keys. The existing `clients:` keys get an `owner` (a user). Enrollment keys
  for a user's machines and slots are owned by that user.
- **Projects** get an `owner` in the router (new `projects` table beside `automation_store`). A
  project id stays unique across users.
- **Migration:** every existing project, key, machine, slot, secret group and data row becomes
  Victor's. Victor's user is the first admin, made from his existing admin key.
- **Groups and sharing** between users are not part of this plan.

### 10.2 Signing in

- `/ui` gets a login page (username and password, or an API key). It creates the same kind of
  cookie session the control center already uses (HttpOnly, SameSite=Strict, CSRF, same-origin
  writes) and replaces the admin key in `localStorage`. One session works for `/ui` and the control
  center.
- Turning on users turns on `client_auth.protect_admin`. With users on, nothing under `/admin` is
  open without a session or key.
- Logins go over the HTTPS listener (11436, self-signed, fingerprint shown) by default; plain HTTP
  login only if the admin allows it (D12). 5 wrong tries in a row make each further try wait 30 s
  (as the secret store does). Sessions expire; the admin can end any session.
- **LAN only:** the router gains an optional client address allow-list (default: private ranges
  only, the admin's own address can never be locked out). The router stays off the internet; how the
  son's PC reaches it is D13.

### 10.3 What a non-admin can and cannot do

| Can | Cannot |
|---|---|
| See their own projects, sessions, queue, Inbox, alerts, usage and logs | See anything of another user's projects, sessions, chats, training data, logs, secrets or usage |
| Use the control center and coordinator for their projects (approve, answer, reorder, pause, start) | Change router settings: backends, personas, routes, budgets, security, storage, training, TLS, users |
| Edit their projects' settings except admin-only fields (6, D17) | Assign slots or agents, pick personas or backends outside what the admin allows |
| Make enrollment codes and install workstations and slots for their own projects | Reach the `shared` secret group or another user's group |
| Set and rotate secret values in their own projects' groups (values stay write-only) | Use router tools that see shared data (the router SQLite and memory MCP servers, bench, Labs, Fleet hosts not theirs) |
| Make and revoke their own API keys, limited to their projects, never with the admin scope | Create projects (unless D18 says yes) |
| Chat with the personas the admin allows | Export training data other than their own (D15) |

### 10.4 Isolation, data by data

Every row gets an owner through its project or its key. Every read that lists data filters by the
caller's user; the admin sees all (D14).

| Data | Today | Phase 4 |
|---|---|---|
| Project settings, drafts, revisions, audit | keyed by project; `/admin/api/automation/projects` unfiltered | filter by project owner |
| Coordinator sessions and messages (`cc_sessions`, `work_sessions`) | project id | filter by project owner |
| Chat threads | `actor` filter already | actor = user |
| Training episodes, datasets, capture records | project id and client id | owner column; lists and exports filtered (D15) |
| Request log, usage events | client id and project id | filter; per-user usage page (D16) |
| Event log, Claude usage log, MCP call log | no owner | add project and owner columns for new rows; old rows admin-only |
| Secrets | group per project; admin API lists metadata | a user lists and sets only their projects' groups |
| Media jobs and files (`/media/a` links) | client-signed links | owner column; lists filtered; signed links keep working |
| Machines, slots, enrollment codes, Fleet | per project | filter by owner; slots show "assigned by admin" |
| Foundry-MCP `/mcp` | one global token, no client auth | per-key access; a non-admin key gets only the servers the admin allows (never router SQLite or memory) |
| Router settings pages | open to any admin key | admin role only |

**The safety net:** every router route is classified (admin-only, owner-filtered, or open: health,
static files). A test lists every route and fails if one is not classified, so a new endpoint can
never ship open by accident. A second test signs in as a non-admin and tries to read and change
each kind of data of another user. Every attempt must be refused.

### 10.5 Agents and backends per user

The agent assignment (8.3) takes a user as owner. The user's keys get a backend allow-list from the
assignment, enforced at routing time, so a fallback never reaches a backend the user was not given
(D20). Where the son's local agents run is D19.

---

## 11. Rojo optional, end to end

Checked in the code (v0.181.303). "Project map" means `default.project.json`.

| Part | Works without Rojo? | Evidence | Gap |
|---|---|---|---|
| Code into the workstation's Studio | Yes: mcp_push (needs the project map) or manual (the implementer copies) | `studio_gate.py:1392-2073, 5194-5201`, `studio_calls.py:458-462` | models (`.rbxm/.rbxmx`) and `.json/.csv/.toml` are not pushed; a model file under test stops the gate (R3) |
| Studio gate, GateRunner, RegressionIndex | Yes; the Rojo server check and sync wait run only in rojo mode; mcp_push does a dry-run push in doctor | `studio_gate.py:4189-4218, 5224-5250`, AU `tests/GateRunner.lua:193-205` | needs the project map (kept in every game) |
| Lune specs | Yes; the loader parses the project map itself, no sourcemap | AU `tests/lune/lib/Loader.luau:2-7, 313` | none |
| selene, stylua | Yes; no sourcemap used | `adapter.py:184-205`, AU `selene.toml` | none |
| Doctor, preflight, client components | Yes; Rojo is an optional component (on by default); checks follow the mode | `components.toml:354-367`, `foundry_client/doctor.py:67-93`, `adapter.py:2702-2714` | `rojo=` must be removed from `preflight_endpoints` and the component turned off by hand (R4) |
| Slot containers | **No.** The image always installs Rojo and runs `rojo serve`; checkout and repair restart Rojo | `contrib/studio-slot/Dockerfile:109-128`, `entrypoint.sh:115-127`, `slot-checkout.sh:7-9, 82`, `slots.py:795-800` | R1 |
| Studio edits back into git | **No.** mcp_push only writes HEAD into Studio and overwrites tagged scripts that differ | `studio_gate.py:1933`, `adapter.py:788-794` | R2 |
| A game that lives only in Studio (no files) | **No** path | not found | R2 |
| Release build check | Needs a place built with `rojo build release.project.json` | AU `tools/release/check_build.luau:14` | R5 |
| A live run of mcp_push | Never run against a real Studio (fake Studio tests only) | v0.181.299 notes, "Not done" | R6 |

**What "Rojo optional" means here:** no Rojo on the developer's machine and no Rojo plugin in their
Studio. Until R1 lands, slots keep their own Rojo inside the container. The developer never sees
it, but the game still needs a project map, which the template provides.

**Gaps to close (phase 5, except R4 and R6):**
- **R1 slot mcp_push.** The slot runs the push bridge instead of `rojo serve`. Checkout and
  repair push instead of restarting Rojo; the slot doctor checks the push. The slot's mode follows
  the project's `studio_sync` (rojo stays possible). Slot image release bump.
- **R2 Studio-first games and hand edits.**
  - `studio_gate import` (one time): reads every script from Studio through the MCP, writes files
    in the project-map layout plus a generated `default.project.json`, tags the instances
    `FoundrySync`, and commits on a new branch for the owner to approve. This is how a game that
    lives only in Studio joins.
  - **Drift guard:** before each push, a tagged script whose Studio source differs from both the
    last push and HEAD is a hand edit. The push leaves it alone, exports it to a `studio-edits/<date>`
    branch, and raises an Inbox item ("3 scripts changed in Studio: keep or discard"). Foundry never
    silently overwrites a person's work (D25).
- **R3 models and non-script files.** A non-Rojo game keeps models in the place (hybrid: scripts
  in git, models in the place). The gate checks that the instances its tests need exist, and a
  sprint that changes models states it in its plan. Optional `export_rbxm` snapshots into
  `assets/models/` for history.
- **R4 seed sets the mode.** For a non-Rojo game, the seed and installer set `studio_sync`, leave out
  the `rojo=` endpoint and turn off the Rojo component and plugin step (phases 1 and 3).
- **R5 release build without Rojo.** The build check reads a place saved from Studio (or keeps the
  Rojo CLI as a build-only tool, never a plugin). Template docs say which.
- **R6 first live mcp_push run.** An owner step on a TEST place: `push --dry-run`, doctor, then one
  gate. Crashmageddon's workstation 2 is the natural first place to run it (D26).
- HTTP Requests must stay on in every TEST place (mcp_push fetches from `127.0.0.1:<bridge>`). The
  template's setup page and the slot doctor check it.

---

## 12. Moving AU onto the kit without breaking its live sprints

Rules for every step:
- No change in what AU's sessions see or what its checks do. **Golden tests:** before the move,
  record the AU adapter's outputs on fixed fixtures (implement, repair and closeout prompts, verify
  rows, required checks, session permissions, readiness rows, `studio_gate calls --dry-run` plans,
  the settings the UI shows). After the move they must be byte-identical.
- Old module paths and `[animaluprising]` keep working until AU's settings change on purpose.
- Deploy only in a sprint gap: run the Lead-case check, read it, then deploy (memory note
  *deploy-after-lead-check*). Never restart the live stack from a planning or build session.
- Phases 2 and 4 change shared router code AU depends on (leases, slots, logins). Both ship with
  their switch off (`agents.enforce`, users off). AU keeps working exactly as today until Victor
  turns them on.
- AU repo changes only through AU sprints Victor approves, queued after owner testing ends (phase 7):
  - `AU-KIT-1`: replace AU's copies of kit tools that are identical.
  - `AU-KIT-2`: move AU's `AU_*` env names to read `game.toml`, keeping `AU` as the prefix.
  - `AU-KIT-3`: adopt the split rules (core from the kit, AU sections into `GAME_RULES.md`).

  Each is optional; AU works without them.
- AU keeps its `au-` agent and skill names through `agent_prefix = "au-"`.

---

## 13. Phases, in release order

Each phase is one or more releases (version bump and notes before the gate, memory note
*bump-before-the-gate-run*), each with an independent review before its gate.

### Phase 1: the Roblox kit (Crashmageddon's base)

| Item | What |
|---|---|
| 1.1 | Golden AU tests, then the adapter move to `projects/roblox/` with shims (section 5) |
| 1.2 | The full `[roblox]` table, AU alias, UI controls and POST allow-list (3.4) |
| 1.3 | Core fixes (3.1) |
| 1.4 | Template v1 (section 4) with a green sample gate, kit core rules (D8), seed choice of `studio_sync` |
| 1.5 | Asset pack in the template, generic `roblox-blender-asset`, asset pipeline settings per project (D10) |
| 1.6 | Generic `roblox-fast-lane`, `roblox-runtime-gate`, `roblox-sprint-resume` skills |
| 1.7 | `projects/roblox/project.example.toml` (OpenCode as the example client, D9); the installer uses it for a Roblox project |
| 1.8 | `new-game` seed command (7.1) |
| 1.9 | Slots for any game: `game_push_url`, the `slot_blender.py` hardcoded `/work/AnimalUprising`, `GAME_*` env and `SLOT_PROJECT` in the slot image (`AU_*` still read); slot image release bump (Fleet warns until slots are rebuilt) |

Two parallel build sessions fit: 1.1-1.3 + 1.9 (adapter and slots) and 1.4-1.8 (template, skills,
seed). The template test (section 5, item 8) joins them at the end.

### Phase 2: sharing one router between coordinators

| Item | What |
|---|---|
| 2.1 | Slot pool and **Assign to** (8.2): release order, document move, key narrowing, reseed, slot doctor, `SLOT_PROJECT` guard |
| 2.2 | Agent assignments and leases (8.3): Access → Agents, lease API, coordinator asks first, budget-rule backstop, closed backends, `agents.enforce` off by default |
| 2.3 | Control center: game chips and the All games view (8.5) |

2.1 and 2.2 touch different files and can be built in parallel. 2.3 can follow Crashmageddon's start.

### Phase 3: the workstation installer (9.2)

One command per OS, components from the project, picked ports, the Linux no-Studio rules (main
slot, hold timing work), non-admin enrollment wiring (finished in phase 4).

### Phase 4: users (section 10)

| Item | What |
|---|---|
| 4.1 | Users, roles, logins, cookie sessions for `/ui`, HTTPS logins, try limits, address allow-list; migration of everything to Victor |
| 4.2 | Owners on projects, keys, machines, slots and secret groups |
| 4.3 | Route classification with the "every route classified" test |
| 4.4 | Data filters (10.4) and the cross-user refusal test |
| 4.5 | Users page (admin), My account page, menus that show only what the role may use, `admin_only` schema fields |
| 4.6 | Per-user agent assignments and backend allow-lists (10.5) |
| 4.7 | New Roblox game page (7.2) |
| 4.8 | Non-admin enrollment codes for workstations and slots |

Security work: an independent security review before the gate, and the switch stays off until
Victor has made the son's user.

### Phase 5: Rojo-free completion (section 11: R1, R2, R3, R5)

Slot mcp_push, the Studio import, the drift guard, model checks, a release build without Rojo.
Phases 4 and 5 touch different code and can be built in parallel.

### Phase 6: kit upkeep

`kit.lock` and `kit upgrade`; playbooks and runbooks; router, bench and doc wording
(`protocolbench`, `evalharness` sample, placeholders).

### Phase 7: AU on the kit

`AU-KIT-1..3` sprints (owner-approved, after owner testing); AU's deployed settings move to
`[roblox]` and the kit module paths; the 35 test files that only use `animaluprising` as a fixture
name move to `my-game`; the shims stay one more release, then go.

### Test strategy

- **Golden AU tests** (phase 1): AU outputs byte-identical before and after.
- **The template is a test project**: seeded into a temp repo, its host gate half and Lune runner
  run (when `lune` is present), plus the adapter's dry runs, in both a Rojo and a mcp_push seed.
- **Two coordinators, one router** (phase 2): two fake coordinators against the lease API: never
  more leases than assigned; wait and grant; a coordinator that dies frees its leases; a project
  with no row gets 0 when enforcement is on; a closed backend is skipped in a fallback chain.
- **Slot move** (phase 2): fake slot host; a slot with a held lock, running gate or busy track
  cannot move; the slot key cannot read the old project's secrets after the move.
- **Users** (phase 4): every route classified; a non-admin is refused on every other-user read and
  write; login try limits; sessions end on disable; migration gives everything to the admin.
- **No Rojo** (phase 5): mcp_push against the fake Studio in a slot layout; import round trip (place
  → files → push = no change); a hand edit is kept and exported, never overwritten.
- The 15 tests that pin AU defaults (Appendix A.3, kind c) change in the same commit as the code.
- Gate as today: tests minus coordinator, then the coordinator tests in two halves, one gate at a
  time, own short `--basetemp`, full output kept (memory notes *gate-split-40-min-cap*,
  *parallel-pytest-basetemp*, *keep-full-test-output*). Passed work is not re-run
  (*never-rerun-passed-work*).
- No test touches the live coordinator, router, slots or AU repo. The live tests are owner steps,
  last (memory note *owner-steps-last*).

---

## 14. Order of work, and when each game starts

1. **Phase 1** (two parallel build sessions), then **phase 2.1 + 2.2** (two parallel sessions).
2. **Crashmageddon's owner steps** (last, Victor): repo and experiences under his account (D7), the
   slot account's edit access, secrets, workstation 2 install, slot assignment (for example 2
   Crashmageddon / 1 AU), agent assignment (for example AU 1 Claude, Crashmageddon 3 Claude), turn
   on `agents.enforce`, the first live mcp_push run if D26 says mcp_push, approve the Sprint
   Manager's first queue. **Crashmageddon starts here.**
3. **Phase 3, phase 4 and phase 5** (4 and 5 in parallel; phase 3 is small).
4. **The son's owner steps** (last, Victor and the son): make the son's user, the son's project
   (import if his game lives only in Studio, D24), the slot account's access to his TEST place,
   slots and agents for him, the son installs his workstation. **The son's game starts here.**
5. **Phase 2.3, phase 6**, then **phase 7** after AU's owner testing ends.

**Not needed for Crashmageddon's start:** users, the All games view (the Inbox already covers every
project), the New Roblox game page, kit upgrade, slot mcp_push, the Studio import, the new installer
command, AU's move onto the kit, test renames, remote lanes.

---

## 15. Risks

| Risk | Guard |
|---|---|
| The adapter move is now on Crashmageddon's critical path, and a 3,600-line adapter plus a 6,300-line gate can break AU mid-testing | golden tests before the move; shims; deploy only in a sprint gap after the Lead check |
| A Crashmageddon session meets hidden AU assumptions (suite ids, boot counts, AU paths in prompts) | the template ships its own GateRunner data; the template test runs the adapter against it; Crashmageddon's first sprint is a small pilot |
| A user sees another user's data through an endpoint nobody filtered | the route classification test fails on any unclassified route; the cross-user refusal test; an independent security review |
| Passwords travel in plain HTTP on the LAN | logins on the HTTPS listener by default (D12) |
| The router is reachable from outside the LAN | the address allow-list; no port forwarding; D13 |
| The `/mcp` global token gives any holder every router tool, including the router's SQLite | per-key MCP access; router-data servers admin-only |
| A son's session falls back to Claude through a persona chain | closed backends per user and project at routing time (D20) |
| A coordinator ignores leases, or the router restarts and forgets them | the budget-rule backstop; leases rebuilt from session heartbeats after a restart |
| Two coordinators overspend before enforcement is on | until `agents.enforce` is on, Victor keeps each coordinator's local caps summing to 5 |
| A slot moves while a gate runs | the old coordinator refuses; `SLOT_PROJECT` guard on the host; force only when the host is idle |
| The slots' Roblox account cannot open a TEST place (Crashmageddon's or the son's) | owner step; the slot doctor checks the place opens |
| A session publishes to the wrong experience | never-publish and TEST-only ids per project; `roblox_cloud.py` reads `game.toml`; publish denies stay |
| A non-Rojo developer's Studio edits are overwritten by a push | the drift guard (R2) keeps them and asks |
| mcp_push has never run against a real Studio | first live run as an owner step on a TEST place with dry run and doctor first (R6) |
| Kit and game drift apart | `kit.lock` and `kit upgrade` (phase 6) |
| AU names hide in core code | phase 1 core fixes; a test greps core packages for `au-` and `AU_` outside the AU package |
| One router serves everything | as today; nothing new. Its restart also locks the secret store, so every game waits for the passphrase |

---

## 16. Decisions

### 16.1 Decided by Victor (2026-12-13)

| # | Question | Answer |
|---|---|---|
| D1 | Where the starter template lives | Inside Foundry, `kits/roblox/template/` |
| D2 | A day-one alias over the AU adapter? | No. Wait for the real kit; Crashmageddon starts on the real `roblox` adapter |
| D3 | Slots | Assignable per project from the UI, in any split, also to another user's project, whenever a slot is free |
| D4 | Workstation | One easy installer for Windows or Linux, every component, several clients and users |
| D5 | Claude split | Agents assigned per project or per user from the router, by backend and count, enforced across coordinators |
| D6 | Strata's local stream | Covered by D5: local agents assigned like any backend |
| D7 | Crashmageddon's experiences | Under Victor's personal account; the slots' account needs edit access to the TEST place |
| D8 | Rules | Kit core rules (general lessons plus the coordinator amendment); each game adds its own |
| D9 | Coding client | OpenCode only, as a per-project setting |
| D10 | Asset pipeline | On from the start for Crashmageddon (Blender, Media_Gen, asset judge) |
| D11 | First queue | The Sprint Manager drafts it from Victor's design notes; Victor approves |

### 16.2 Open questions

| # | Question | Recommendation |
|---|---|---|
| D12 | How do users sign in on the LAN: only over the HTTPS listener (self-signed, fingerprint), or also plain HTTP? | HTTPS only by default; plain HTTP login only if you switch it on |
| D13 | Is the son's PC on the same home network as the router? If not: no access, or a VPN you run (WireGuard or Tailscale)? | Home LAN only for now; a VPN later if needed; never a port forward |
| D14 | As admin, do you see the son's sessions, chats and training data? | Yes, marked as his; he knows you can |
| D15 | The son's training data: kept and in your exports, kept but left out of exports unless you tick his user, or not captured? | Kept and tagged, left out of exports unless you tick it |
| D16 | What usage does a non-admin see? | Their own usage and agents in use, plus a shared-limit status (ok or tight); no other user's numbers or account details |
| D17 | Which project settings are admin-only? | Slots, agent assignments, allowed personas and backends, router endpoints, never-publish ids and publish mode; the rest the owner may change |
| D18 | Who creates projects: only you, or users too? | Only you for now (the New Roblox game page) |
| D19 | Where do the son's local agents run: your Strata (shared with AU and Crashmageddon fallbacks) or a local model on his own PC registered as his backend? | His own PC if its GPU can run one; otherwise your Strata with his assignment |
| D20 | Should a user's or project's sessions be blocked from falling back to a backend outside its assignment? | Yes, always |
| D21 | Do Lead, reviewer and helper calls count against agent assignments? | No (as today); backend stream limits still bound them |
| D22 | If a slot's current coordinator is offline, may you force the slot to another project once the host shows it idle? | Yes, with a confirm |
| D23 | One Roblox account for every slot (added to each TEST place, the son's too), or one per user? | One account, added as a collaborator to each TEST place |
| D24 | Does the son's game today live only in Studio (no files)? | Tell us. If yes, the Studio import (R2) runs before his first sprint |
| D25 | When a non-Rojo developer edits a script by hand in Studio: keep it and ask (export to a branch plus an Inbox item), or forbid hand edits? | Keep and ask |
| D26 | Crashmageddon's Studio sync on workstation 2: Rojo, or mcp_push (also the first live test of the no-Rojo path)? | mcp_push, with a dry run and doctor first; switch to Rojo if the first run fails |
| D27 | Workstation 2's OS now: Windows (its own Studio for main-line gates and timing work) or Linux (all Studio checks on slots, timing work waits)? | Windows |
| D28 | Do two users ever share one computer at the same time (two OS accounts, two clients)? | No; one user per machine. Ports are picked anyway |

---

## Appendix A: Foundry files that mention AU, by layer

Layers: **core** = core code to make game-neutral; **kit** = Roblox kit; **au** = AU-only;
**doc** = example text or history (reword when touched, or leave).

### A.1 `foundry_coordinator/projects/animaluprising/`

| File | Layer | Note |
|---|---|---|
| `adapter.py` | kit (AU values to a subclass) | Roblox plus AU repo conventions; constants in 3.4 |
| `studio_gate.py` | kit | devices `AU_*`, `RUN_LAST = {"S46"}`, `UI-v3` folder, `_G.__AU_*` globals |
| `lune_cache.py`, `kilo_checkpoint.py`, `closeout_template.py`, `review_sheet.py`, `reference_render.py` | kit | names and doc references only |
| `kilo_skills/au-fast-lane/` | kit (generic copy) + au | |
| `kilo_skills/au-blender-asset/` | kit (generic copy) + au | |
| `kilo_skills/au-roblox-world-building/` | au | |
| `RULE_AMENDMENT.md` | au (the kit template ships the rule already applied) | |
| `project.example.toml` | au (a generic copy becomes `projects/roblox/project.example.toml`) | |
| `queue.example.md` | au | |

### A.2 Everything else

| File | Layer | Fix |
|---|---|---|
| `config.example.yaml` | doc | preset rename |
| `foundry_automation/schema.py` | kit (+3 au keys) | `[roblox]` table; module defaults; slot keys |
| `foundry_automation/studio_sync.py` | kit | `TABLE = "roblox"`, fall back |
| `foundry_automation/role_rules.py` | kit inside core | Studio deny lists from the kit |
| `foundry_automation/service_map.py` | kit | Rojo service from the kit |
| `foundry_automation/document.py` | doc | |
| `foundry_client/config.py` | doc | |
| `foundry_client/doctor.py` | kit | any Roblox project |
| `foundry_client/resources.py` | kit | match `studio_gate` anywhere |
| `foundry_coordinator/adapters/base.py` | doc | |
| `foundry_coordinator/adapters/project.py` | core | Studio hook out of the generic adapter |
| `foundry_coordinator/assistant.py` | doc | |
| `foundry_coordinator/autoheal.py` | kit | |
| `foundry_coordinator/build_rerun.py` | kit | mirror name |
| `foundry_coordinator/builder.py` | core (au text) | `[builder]` settings |
| `foundry_coordinator/check_cache.py` | doc | |
| `foundry_coordinator/cli.py` | doc | |
| `foundry_coordinator/client_api.py` | doc | |
| `foundry_coordinator/profile_drift.py` | au + kit | split rows |
| `foundry_coordinator/projects/_template/project.example.toml` | doc | |
| `foundry_coordinator/slot_blender.py` | kit (AU bug: hardcoded `/work/AnimalUprising`) | use the game mirror name |
| `foundry_coordinator/slots.py` | kit | defaults, `au_push_url` |
| `foundry_coordinator/studio_calls.py` | kit | runner default, `AU_LUNE_CACHE_DIR` |
| `foundry_router/bench.py` | doc | |
| `foundry_router/db.py` | core | seeded persona text |
| `foundry_router/evalharness.py` | doc | fictional project in the honesty prompt (with its test) |
| `foundry_router/kilo_roles.py` | doc | |
| `foundry_router/machines.py` | kit | `game_repo_name`, `au_push_url` |
| `foundry_router/media.py` | doc | |
| `foundry_router/profiles.py` | core | preset `kilo-default`, alias kept |
| `foundry_router/protocolbench.py` | kit | "a Roblox game" |
| `foundry_router/server_notes.py` | doc | |
| `foundry_router/ui/static/automation.html` | doc | placeholders |
| `foundry_router/ui/static/index.html` | doc | placeholders |
| `foundry_router/ui/static/setup.html` | doc | placeholders |
| `foundry_training/adapters/cline.py` | doc | |
| `foundry_training/adapters/gate.py` | kit | verdict path from settings |
| `foundry_training/curate.py` | doc | |
| `install/junction/docker-compose.yml` | kit | `FOUNDRY_PROJECT` required, `GAME_*` env |
| `install/slot.ps1` | kit | mirror name rule |
| `tools/migrate_au_watcher.py` | au (one-off) | delete |
| `contrib/coordinator-pilot/README.md`, `run_pilot.py`, `mock_backends.py` | au | keep as the AU pilot |
| `contrib/coordinator-pilot/fixture-game/project.toml.template` | doc | |
| `contrib/media-adapter/README.md`, `install.ps1`, `install.sh` | doc | placeholders |
| `contrib/skills/ROBLOX_SKILLS.md`, `roblox-audio/references/audio-production-notes.md` | kit (already) | |
| `contrib/studio-slot/README.md` | kit doc with AU data | AU table to an appendix |
| `contrib/studio-slot/docker-compose.yml` | au (owner-PC instance) | `.env` override |
| `contrib/studio-slot/entrypoint.sh`, `rojo-seed.sh`, `slot-checkout.sh` | kit | `GAME_*` env |
| `contrib/studio-slot/slot-secrets.py` | doc | |
| `contrib/studio-slot/proxmox/.env.example` | doc | |
| `contrib/studio-slot/proxmox/docker-compose.yml`, `docker-compose.lanes.yml` | kit | `SLOT_GAME` required |
| `contrib/studio-slot/proxmox/setup-host.sh` | kit + au | AU live place id from settings only |
| `docs/STUDIO_GATE.md` | kit (rewrite) + au | |
| `docs/UI_SPRINT_MODEL_POLICY.md`, `docs/COORDINATOR_REPORT.md` | au | |
| `docs/plans/AU_UI_REWORK_PLAN.md` | au | |
| `docs/FAST_LANE.md`, `docs/DISTRIBUTED_FOUNDRY.md`, `docs/AUTOMATION_CONFIG.md`, `docs/KILO.md` | doc (follow the renames) | |
| `docs/AUTOMATION_GUI.md`, `BUDGETS.md`, `CONTROL_CENTER.md`, `COORDINATOR.md`, `HELPER_POLICY.md`, `HELPER_UTILIZATION_FIXES.md`, `INSTALL_SLOTS.md`, `INSTALL_WORKSTATION.md`, `LEAD_PILOT_CHECKLIST.md`, `LEAD_SPRINT_MANAGER.md`, `MEDIA.md`, `OPENCODE.md`, `PROACTIVE_LANES.md`, `RELEASE_NOTES.md`, `SECRETS_STORE.md`, `SPRINT_LIFECYCLE.md`, `TRAINING_DATA.md`, `TRAINING_DATA_REPORT.md`, `UPGRADE_UI02_RECOVERY.md` | doc | |
| `docs/plans/DISTRIBUTED_FOUNDRY_CUTOVER.md`, `DISTRIBUTED_FOUNDRY_PLAN.md`, `FOUNDRY_SKILLS_DELIVERY_PLAN.md`, `OPENCODE_BACKEND_PLAN.md`, `TURNAROUND_RECIPE_PLAN.md` | doc (history) | |
| `reports/ASSET_PIPELINE_REVIEW_2026-11.md` | au | |
| `reports/PLAYBOOK_DESIGN.md` | doc | |

AU names the `animal ?uprising` grep does not catch (all phase 1):

| File | Layer | Fix |
|---|---|---|
| `foundry_coordinator/helpers.py` | core | agents from `agent_prefix` |
| `foundry_coordinator/lanes.py`, `proactive.py` | kit | default skill names from settings |
| `foundry_coordinator/memory/manager.py` (+ comments in `scope.py`, `bookkeeping.py`) | core | `adapter.commit_env` |
| `foundry_client/lane.py` | kit | `<PREFIX>_LUNE_*` |
| `foundry_coordinator/kilo_config.py`, `services.py`, `skills_preload.py` | core (au names) | `[builder]` settings |
| `foundry_coordinator/slotkeep.py` | kit | `game_push_url` |
| `engine.py`, `live_tests.py`, `tracks/merge.py`, `context_window.py` | doc | comments |

### A.3 The 88 test files

| Kind | Count | What to do |
|---|---|---|
| (b) test the AU adapter, gate or AU modules: `tests/coordinator/` test_animaluprising, test_au_build_checkpoint, test_au_evidence_contract, test_au_guard_runner, test_au_review_evidence, test_audit_d_decisions_commits, test_builder_per_model, test_evidence_ledger, test_fast_lane, test_lane_phase_c, test_live_tests, test_lune_speed, test_mcp_stdio, test_opencode_followups_v256, test_orphan_studio_lock, test_pins, test_planner_handoff, test_ref_views, test_reference_render, test_revamp_gate, test_revamp_scope, test_revamp_subagents, test_review_sheet, test_rules_streamline, test_scope_v01451, test_skills_install, test_studio_calls, test_studio_gate, test_studio_gate_calls, test_studio_sync_v299, test_studio_tracks_v0145, test_throughput_e, test_tracks_analysis, test_ui02_partial_build, test_w1_nohuman; `tests/` test_agent_servers_v298, test_port_and_deny_v303, test_prod_review_v294 | 38 | keep importing the old paths (shims) in phase 1; they become the golden net; move to kit paths in phase 7 |
| (c) pin an AU default or load AU's real profile: test_lead_manager, test_workstation_client, test_training_data_safety_v297, training/test_acceptance (AU profile); test_slots, test_slotkeep, test_lane_b3, test_lane_windows, test_machines, test_machines_install, test_slot_installers (mirror default); test_persona_profiles, test_operations, test_settings_gui_parity_automation, test_eval_honesty_real_answers (preset, key, eval text) | 15 | change in the same commit as the code they pin |
| (a) `animaluprising` only as a fixture name or path: `tests/client/` test_client_w5, test_resources, test_setup_wizard, test_studio_reopen, test_workstation_install; `tests/coordinator/` fixtures/fake_mcp_server, test_build_journal, test_crashguard, test_infra_wait, test_selfheal_rerun, test_lane_review_followups, test_lead_full_authority, test_situation, test_slot_fetch, test_visual_full_list, test_visual_model_approval; `tests/` test_automation_store, test_automation_ui, test_automation_view, test_blender_pool, test_budget_caps, test_code_checks, test_lane_keys, test_media_adapter, test_orchestration, test_protocol_v220, test_role_rules, test_role_rules_w2, test_secret_store, test_slot_blender, test_slot_secrets, test_slot_ssh, test_training_switches, test_workstations; `tests/training/` test_integration | 35 | leave; bulk rename to `my-game` in phase 7 |

---

## Appendix B: the AU repo, by layer (read only, 2026-12-13)

| Path | Layer |
|---|---|
| `rokit.toml`, `selene.toml`, `stylua.toml`, `.gitattributes`, `.vscode/settings.json` | kit template |
| `wally.toml`, `wally.lock` | kit template after cleanup (package name) |
| `default.project.json`, `release.project.json` | kit template after cleanup (name, per-test mounts, AU asset folders) |
| `.gitignore`, `.git/info/exclude`, `.clinerules` | kit template after cleanup |
| `AGENT_RULES.md` | split: core sections to the kit (4), §1a applied in the kit, AU sections (§15, 17, 19, 22, 23, 25, 26, 28, 29, 31, 33, history) stay AU |
| `docs/rules/SESSION_CORE.md`, `CLINERULES_CORE.md`, `FAST_LANE_RULES.md` | kit template after cleanup (paths, ids, rojo port, lock path) |
| `kilo.jsonc` (untracked, Foundry-written) | kit template rendered by Foundry; LAN IPs, user paths and `au-*` names become settings |
| `.kilo/rules/*`, `.kilo/skills/roblox-*` | kit |
| `.kilo/skills/au-*` | kit (generic copies of runtime-gate, fast-lane, sprint-resume, blender-asset) + au (ui-v3, world-building) |
| `tools/gate.ps1`, `run_regression.md`, `hash_fnv.*`, capture scripts, `ScrollSweep.lua`, `coord/lock.py` | kit template (after cleanup) |
| `tools/guard/{run,outline,eol}.py` | kit template |
| `tools/guard/{checkpoint,done_check,plan_new,guardlib,selftest_all}.py`, `staged/` | kit template after cleanup |
| `tools/guard/apply_rules.py` | au (one-time) |
| `tools/hooks/*` | kit template after cleanup (`AU_ALLOW_*`, banner, ledger check optional) |
| `tools/release/BuildCheck.luau`, `check_build.luau` | kit template |
| `tools/release/require_allow.json`, `live_config_sample.json` | au data (schema to the kit) |
| `tools/assets/roblox_cloud.py` | kit template after cleanup (universe/place ids, key path) |
| `tools/assets/` 2D, audio and generic asset tools | kit asset pack |
| `tools/assets/` ledger, Bible, AssetIds pipeline | kit asset pack after cleanup |
| `tools/assets/face_textures*.py`, `castle_anchor_check.py` | au |
| `tools/blender/` shared kit files, `fbx_settings*.json`, `r15/`, `rigs/`, `ref_template.json` | kit asset pack |
| `tools/blender/build_*.py`, `adopt_*.py`, `palettes/`, `kits.json` AU parts | au |
| `tools/lune/clip_to_rbxm.luau`, `walkthrough/build_report.py` | kit |
| `tools/localization/*`, `pt_diff.luau`, `split_bible.py`, `state_archive.py` | kit after cleanup |
| `tools/mapplan_dump.luau`, `tour_map_sample.luau`, `run_s0*.py`, leftovers | au / drop |
| `tests/GateRunner.lua` | kit template after cleanup (AU data out) |
| `tests/RegressionIndex.lua` | format = kit, rows = au |
| `tests/lune/run.luau`, `lib/T.luau`, `Loader.luau`, `ServiceHarness.luau` | kit template (env prefix) |
| `tests/lune/lib/` others, `specs/`, `negative/` | au |
| `tests/lib/{StoryHarness,VisHarness,VisDiff,UiLayoutCheck}.lua` | kit template |
| `tests/lib/ActionMatrix_*`, `tests/*_check.lua`, `tests/checks/` | au |
| `src/server/ServiceLoader.lua`, `Runtime.server.lua`, `src/client/ControllerLoader.lua`, `Runtime.client.lua`, `src/shared/Net/Net.lua`, core `Util/*` | kit template |
| `src/shared/Config/Environment.lua` | kit template after cleanup (ids) |
| `src/` everything else (services, enemies, map, UI, VFX, config, `Remotes.lua`, AU utils) | au (later candidates: PlayerDataService, LiveConfigService, analytics hooks, walkthrough, playtest bots) |
| `docs/ARCHITECTURE.md`, `PIPELINE_RUNBOOK.md`, `COORDINATOR_GUIDE.md`, `ASSET_PIPELINE.md`, `ASSET_AUTOPILOT.md`, `ENVIRONMENT.md`, `SETUP.md` | kit template after cleanup |
| `docs/VISUAL_FEEDBACK_RULE.md` | kit template |
| `docs/playbooks/` PB1, PB2, PB3, PB4, PB5, PB8, PB9, `templates/` | kit after cleanup |
| `docs/playbooks/` PB6, PB7 | au |
| `docs/runbooks/` (all but LAUNCH_WEEK) | kit after cleanup (ids) |
| `docs/runbooks/LAUNCH_WEEK.md`, `ANALYTICS.md`, `MASTER_ORDER.md`, `SPRINTS*.md`, `S14Plan.txt`, `THIRD_PARTY_ASSETS.md`, `README.md`, `design/`, `content/`, `localization/` | au |
| `docs/memory/`, `docs/progress/`, `docs/evidence/` | au content; empty folders + format docs to the kit |
| `assets/`, `place_backups/`, `precode/` | au |
| `.plan/`, `.tracks/`, `tmp/`, `build/`, `screenshots/`, scratch files, `Packages/` | not tracked; folder conventions only |

Hardcoded AU identifiers the kit must read from `game.toml` or settings: LIVE universe 10756541570,
TEST universe 10772507751, TEST place 77417134434265, AU live place 138024886323256 (slot
never-publish), `C:\Roblox\_secrets\roblox_open_cloud_key.txt`, `C:\Roblox\_scratch`,
`C:\Roblox\AssetLibrary`, `C:\Users\shock\.rokit\bin`, the `AU_` env prefix, LAN IPs in `kilo.jsonc`,
Rojo port 34872, "Victor" in tool flags.
