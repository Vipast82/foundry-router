# Roblox game factory: one Foundry, many Roblox games, more than one user

**Status:** BUILT, except phase 7 (AU on the kit, after AU's owner testing). Revision 6, 2026-12-13;
last checked against the code on 2026-12-21 (v0.181.371). All decisions are in section 17. The text
below says what was planned; "Changed on purpose" lists where the build differs. The owner steps
(section 15) and the pilots on real machines are still to do.

**Changed on purpose:**
- Git hosting settings are an admin's to change. A game's owner picks the hosting when the game is
  made and sets up its mirrors on the New Roblox game page.
- An admin gives slots and agents to a **user** as a pool; the user splits them over their own
  games (8.2, 8.3). A user's slots are run by an admin's coordinator (D44), or by the user's own
  workstation once an admin turns on users' own slot keys (D73, v0.181.375).
- A slot whose reseed failed stays on its new project in "error" and is tried again every 30
  minutes; it does not go back unassigned (D48).
- Agent leases are kept in the router's SQLite and renewed by a 2-minute tick, not carried by the
  session heartbeat (D54).
- The Roblox account check (8.2 step 7) runs before anything is written to or played in a slot's
  place: at every gate, reseed and slot start, and once an hour. It cannot run before Studio opens
  its place when the container starts, because Studio names its account only then.
- `SettingsStore` is not in the template (section 4): it is built on a game's own settings list.
- A LAN repo made by Foundry is pushed whole: `git_provider = forgejo` never sends in chunks unless
  `push_chunk_mb` says so (12.2).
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
  router login, Victor stays admin, and each user sees only their own projects and data. Users
  create their own projects (D18), but those projects get only the slots and agents Victor gave
  that user. Each user has their own Roblox account, so a slot moved to another user's project
  is signed out and waits for that user to sign in themselves (D23). Phase 5 finishes the
  Rojo-free path: slots without Rojo, importing a game that lives only in Studio (a hard
  prerequisite for the son's game, D24), and never overwriting a hand edit made in Studio (D25).
- **One workstation installer, OS chosen at install (D4, D27, phase 3)**, like the slot installer.
  It checks the machine against a recommended minimum spec and warns. A Linux workstation has no
  Studio: its Studio checks go to slots, and timing-sensitive work waits for a Windows machine.
- **Git hosting is a per-project setting (D31, D37, section 12):** GitHub, a LAN Forgejo server, or
  both (one primary plus a mirror). Forgejo runs in its own LXC with nightly NAS backups and an
  optional GitHub mirror per repo (D32-D34); the New Roblox game page creates repos there (D36).
  AU and Crashmageddon stay on GitHub for now. Foundry-Router's own release source becomes a setting:
  `github` (default), `local` or `both` (D35). Nothing moves now.
- **Slot desktops stay open on the LAN (D30),** an accepted risk; a VNC password is an optional
  switch.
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

**His answers (2026-12-13, see section 17 for the full table):** template inside Foundry; wait for
the real kit; slots assignable per project in any split, also to another user's project; one easy
installer for Windows or Linux that works with several clients and users; agents assigned per
project or per user from the router, by backend and count; Crashmageddon under his personal
account; kit core rules plus each game's own; OpenCode only as a per-project setting; asset
pipeline on from the start; the Sprint Manager drafts the first queue.

**His answers to D12-D28 (2026-12-13):** HTTPS-only sign-in by default; the son's PC on the home
network only; the admin sees the son's data, marked as his; the son's training data kept but out of
exports unless ticked; non-admins see only their own usage plus an ok/tight status; the admin-only
settings as listed; **users create their own projects**; agents for a user come from the same
assignment as D5; no fallback outside an assignment, ever; Lead, reviewer and helper calls not
counted; force-moving a slot allowed with a confirm; **one Roblox account per user**; the son's game
lives only in Studio, so the import comes first; Studio hand edits kept and asked about;
Crashmageddon on mcp_push; **the OS chosen in the installer, with a minimum spec check**; one user
per machine.

**His answers to D29-D31 (2026-12-13):** users move their own slots and split their agents
between their own projects, inside what the admin gave them; **slot desktops stay open on the LAN**;
the son's repo goes on his own GitHub account or a git server Victor may run on the LAN, so git
hosting becomes a per-project setting.

**His answers to D32-D37 (2026-12-13):** Forgejo, in its own LXC; NAS backups for every repo plus a
GitHub mirror per repo when the owner ticks it; Foundry-Router's releases stay on GitHub, but the
release source becomes a setting with three choices, `github`, `local` or `both` (publish to both;
installers and updates try one, then the other), default `github`; the New Roblox game page creates
repos and deploy keys on the LAN Forgejo; AU and Crashmageddon stay on GitHub for now, revisited
after a month of good backups, and per-project git hosting may also be GitHub, LAN or both.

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
| `projects/roblox/project.example.toml` | AU's profile minus AU values | what new-game and the New Roblox game page copy for a new game (its automation, skills and all three asset parts on since v0.181.367) |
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
`contrib/coordinator-pilot/` (an AU pilot), `tools/migrate_au_watcher.py` (one-off; deleted in v0.181.371),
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
| `asset_pipeline` | AU-only Blender pool, Media_Gen and asset judge settings | on or off per game (Crashmageddon: on, D10); off = none of the three (v0.181.367) |
| `test_universe_id`, `test_place_id`, `live_universe_id`, `never_publish_place_ids` | AU files and slot settings | from the new-game step; since v0.181.367 the Studio gate enforces them (AU: only its LIVE ids, once set) |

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
| Runtime code | `src/server/ServiceLoader.lua`, `Runtime.server.lua`, `src/client/ControllerLoader.lua`, `Runtime.client.lua`, `src/shared/Net/Net.lua`, core `src/shared/Util/*` (Signal, Trove, Timer, TableUtil, Rng, Environment) | an empty `Remotes.lua`; `Config/Environment.lua` reads ids from config |
| Rules (D8) | `AGENT_RULES.md` = kit core (sections 1-14, 16, 18, 20, 21, 24, 27, 30, 32, 34, the Blender and visual sections) with the coordinator amendment (§1a) applied; `docs/rules/SESSION_CORE.md`; `docs/rules/FAST_LANE_RULES.md`; `docs/rules/GAME_RULES.md` (empty, the game's own rules on top) | paths, ids and "Victor" become settings or "the owner"; Rojo lines only in a Rojo game |
| Docs | `docs/ARCHITECTURE.md` skeleton, `PIPELINE_RUNBOOK.md`, `COORDINATOR_GUIDE.md`, `VISUAL_FEEDBACK_RULE.md`, playbooks PB1/PB2/PB5/PB9 and templates, runbooks (test experience, update, rollback, restore, live switches), a "Studio sync" page per mode | AU history removed |
| Folders | `docs/progress/` with `STATE.md` and `_SUMMARY_TEMPLATE.md`, `docs/memory/`, `docs/evidence/`, `MASTER_ORDER.md` (empty table), `.gitignore` (generic lines only) | |
| Agent config | `kilo.jsonc` and `opencode.jsonc` are NOT committed (Foundry writes them). The kit keeps a template Foundry renders: provider = this router, personas, the two Studio MCP servers at the pinned version, the Studio script-write denies, skill allow-list, agents named from `agent_prefix`. `.kilo/rules/` and `.opencode/` rule pointers are committed | |
| Asset pack (D10: in v1) | `tools/blender/{_bl,envkit,rig_common,rig_quadruped,r15_fit,retarget_r15,export_fbx,export_clip_json,mesh_report,render_views,ref_setup,ref_iou,palette_remap,pack_images,calibrate_export}.py`, `fbx_settings*.json`, `r15/`; 2D/audio tools; asset ledger tools with neutral wording; `docs/ASSET_PIPELINE.md` | on when `[roblox] asset_pipeline` is on |

**Seed choices.** The seed asks for `studio_sync` (rojo, mcp_push or manual). A non-Rojo game gets
no rojo pin, no Rojo plugin step, no `rojo=` preflight endpoint and the client's Rojo component
off. The project map file stays. `--rojo-fallback` keeps the rojo pin in `rokit.toml` (installed
but not running) so a game can switch to `rojo` later without a new seed; Crashmageddon uses it
(D26).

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
   (section 13). The move must keep them byte-identical. This is the only thing that makes the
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
  Admin-only fields (D17): `slots.*`, agent assignments, allowed personas and backends, router
  endpoints, never-publish ids and the publish mode. The project owner may change the rest.
  Inside what the admin gave their user, the owner may move their own slots between their own
  projects and split their agents per project (D29). Giving resources to a user stays admin-only.
- A short **Game** card on top of each Roblox project: owner (user), name, kit version, TEST/LIVE
  ids, studio sync mode, active workstation, slots, agent assignment, asset pipeline on/off.
- The control center gets a game chip (and an owner chip for the admin) on every session and queue row.

---

## 7. Creating a new game

### 7.1 Crashmageddon (phase 1 tools, by an admin)

1. Victor: create an empty GitHub repo `Vipast82/Crashmageddon` and a TEST and a LIVE experience
   under his personal account (D7). His slots are signed in with his own Roblox account (D23), which
   owns the TEST place, so no extra access step is needed. (Owner step.)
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

Setup → Projects → **New Roblox game**, open to every signed-in user (D18):
- Fields: id, display name, repo URL (empty or existing), studio sync mode, "game lives in Studio
  only" (runs the import first, section 11), coding client, personas (from those the admin allows
  the user), TEST/LIVE ids, secret names.
- It does 7.1 steps 3-5 and shows the enrollment code and install command.
- **The project belongs to whoever creates it.** The admin can also create one for any user.
- **No self-granted resources.** A new project gets nothing of its own. It draws from the slots and
  agents the admin gave its owner (sections 8.2, 8.3). With no slots or agents given yet, the page
  says so, and the project waits with "no agents assigned" in its owner's Inbox.
- Project ids are unique across all users; a taken id is refused with a plain message. The admin
  sees every project, with its owner.
- The seed never writes into a repo that already has commits. For a game that lives in Studio
  only, the seed lays down the template, then the import adds the game's scripts on a branch the
  owner approves (section 11, R2).

The CLI `new-game` (7.1) stays for the admin and for a Linux workstation.

---

## 8. Several games at once

### 8.1 Who owns what

| Thing | AU (Victor) | Crashmageddon (Victor) | Son's game (son) |
|---|---|---|---|
| Router | one router at 192.168.0.112, LAN only | same | same; his PC is on the home network (D13) |
| Coordinator | this workstation | workstation 2 | son's PC |
| Coding client | Kilo (as today), port 4096 | OpenCode, 4120 (D9) | his choice, per project |
| Studio | Victor's Studio here: owner testing, fixes, main-line gates under `studio-reserve` | workstation 2's Studio if it is installed as Windows; slots only if Linux (OS chosen at install, D27) | his own Studio |
| Studio sync | rojo (as today) | mcp_push, dry run and doctor first; Rojo if the first real run fails (D26) | mcp_push, after the Studio import (D24) |
| Roblox account on slots | Victor's | Victor's | the son's (D23) |
| Slots | assigned in the UI, for example 1 | for example 2 | from the slots Victor gives the son's user |
| Agents | for example 1 Claude (cleanup) | for example 3 Claude | for example 2 local, given to his user |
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
   place in the slot's Studio, run the slot doctor (right Roblox account, place opens, MCP
   connects, HTTP requests on).
5. The slot shows **ready for B**. A failure leaves it unassigned with the doctor's reason.

Steps 1-5 are a move inside one user. A move to another user's project adds a sign-out and a
sign-in (below).

**Force (D22).** If A's coordinator is offline and the slot host shows the slot idle (no
`.slot.lock`, no live gate marker), the admin may force the move after a confirm that names the
slot, both projects and both owners. A's coordinator learns of it at its next config pull, and a
sprint that still thinks it holds the slot fails as tooling, never as a pass.

**Defence in depth:** the slot's env carries `SLOT_PROJECT`; slot scripts and the gate marker refuse
a command for another project. The slot host keeps each game's mirror in its own folder.

**Two levels of assignment.**
- The admin gives slots to a **user** (Access → Machines, admin only).
- Inside a user, a slot is assigned to one of that user's projects. Within one user, slots move
  freely between projects with no sign-in step (D23), and the user does it themselves on their
  own Machines page (D29). The admin can too.
- A slot the son installs on his own hardware belongs to his user from the start.

**One Roblox account per user (D23).** Victor's slots are signed in to Victor's Roblox account, the
son's to the son's. Each user record holds a `roblox_user_id` (set by the user or the admin, UI
control plus POST allow-list). Foundry never types a Roblox password; the user signs in themselves.

**Moving a slot to another user's project** (steps 1-3 as above, then):
4. **Sign out.** The reseed wipes the Studio sign-in volume (`studio-home`, the one
   `docs/INSTALL_SLOTS.md` lists as slot state) before anything else, so the old user's Roblox
   session never stays on a slot. If the optional VNC password is on (D30), it changes to the one in
   the new project's secret group (`SLOT_VNC_PASSWORD`).
5. **The slot doctor checks the account.** Through the Studio MCP it reads the signed-in Roblox user
   id (`StudioService:GetUserId()`) and compares it with the new owner's `roblox_user_id`. No
   account or the wrong one gives the slot state **needs sign-in**. Gates never run on it.
6. **The new owner signs in.** An Inbox item for the new owner ("Slot 2 needs your Roblox sign-in")
   carries the slot desktop link (noVNC), plus its password hint when the optional password is on. The owner signs in to Roblox
   there, and the doctor re-checks every few minutes and on a **Check again** button. When the ids
   match, the reseed opens the new owner's TEST place, and the slot shows **ready for B**.
7. The same check runs at every slot start, so a slot signed in to the wrong account (after a
   manual change, say) stops with "wrong Roblox account" instead of opening a place it should not.

The new owner's TEST place opens with their own account (owner or collaborator), so no
cross-account access step is needed.

**Slot desktops stay open on the LAN (D30).** Today the desktop (noVNC) is on the LAN with no
password by default (`docs/INSTALL_SLOTS.md:127-136`), and it stays that way with users on. This is
an accepted risk: anyone on the home network can open any slot's desktop and use the Studio signed
in there, with that user's Roblox account (section 16). The per-slot VNC password that exists today
(`SLOT_VNC_PASSWORD` in the project's secret group) stays an optional switch, off by default: Access
→ Machines → slot → **VNC password** (UI control plus POST allow-list). Nothing requires it.

**Limits stay:** no frame timing work and no 2-player tests where memory is short (memory note
*slots-no-timing-work*).

### 8.3 Agents: assigned per project or per user by the router (D5, D6, phase 2)

This replaces the fixed day-one split and the per-coordinator `claude_*` caps as the deciding limit.

**Access → Agents (admin):** a table of assignments. Each row has:
- an owner: a project, or a user (all of that user's projects together);
- a backend group: Claude, GPT, local (Strata), OpenRouter, or any other backend pool the admin
  registers (groups are lists of backends, editable). There is no special rule for any machine
  (D19): if the son's PC runs a local model later, the admin registers it as a backend, puts it in
  a group and assigns it like any other;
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
- **Backends outside the assignment are closed (D20).** A user's or project's calls never fall back
  to a backend group it has no assignment for. The router skips those models in the persona's
  chain. If nothing in the chain is open, the session waits or fails with a plain reason ("no
  assigned backend can serve Foundry-Implementer for crashmageddon"), never a silent switch.
  Example: the son's local-only sessions never reach Claude.
- **A user's projects share the user's assignment (D18).** A project a user creates gets no agents
  of its own. It draws from its owner's user row. The owner may split that row per project (for
  example 1 of their 2 local agents to each game) on their own Agents page (D29). Nobody but the
  admin can add rows or raise a user's counts.
- Lead, reviewer and helper calls are not agents and are not counted (as today); backend stream
  limits and budget rules still bound them (D21). The closed-backend rule still applies to them.
- `[resources] claude_agents` and friends stay as a local ceiling only. With the router assignment
  on, the project settings page shows "decided by the router" next to them. `max_agents`
  (parallel tracks) stays per coordinator.
- **Off by default.** The switch `agent_leases.enforce` ships off; coordinators keep today's local caps
  until Victor fills the table and turns it on. Turning it on with no row for a project gives that
  project 0 agents, and the page says so before saving.

Every new setting (the assignments, groups, `agent_leases.enforce`, lease timeouts) gets a UI control and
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
   so the son runs one thing. The GUI stays the easy path. **The OS is a choice, not a fixed plan
   (D27):** Access → Machines → Add workstation asks for Windows or Linux and gives the matching
   download and command. The same project can move between a Windows and a Linux workstation
   later (one active at a time).
1a. **Spec check** (9.4): the installer, the Setup wizard and `status` check the machine against
   the recommended minimum and warn.
2. **A project from the kit**: a project created as Roblox gets `projects/roblox/project.example.toml`
   (today any game without its own example gets the generic `_template`).
3. **Components follow the project**: OpenCode or Kilo from `[client] kind`; Rojo and its plugin
   only when `studio_sync = "rojo"`; Blender and the Media_Gen client when the asset pipeline is on;
   no `rojo=` preflight endpoint in a non-Rojo game.
4. **Ports picked, not fixed**: the client, Kilo/OpenCode, Rojo and the push bridge take the next
   free port when the default is taken, and record it in `client.toml`.
5. **Non-admin enrollment** (with phase 4): a user makes an enrollment code for their own project
   on their own Access → Machines page and runs the installer on their own PC. The keys it creates
   belong to that user and are limited to their projects. A user can also enrol a slot host they own
   with the slot installer; those slots belong to their user.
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
- **Two users on one machine: not supported (D28).** One user per machine. The installer refuses to
  enrol a second user's code on a machine that already has a client for another user, with a plain
  message. Ports are still picked automatically (9.2, item 4), so a second client of the SAME user
  or a leftover program on a default port never blocks the install.

### 9.4 Recommended minimum specs, and the check

Starting points from what runs today (the workstation LXC sizes in `docs/INSTALL_WORKSTATION.md:178`,
the slot sizes in `docs/INSTALL_SLOTS.md:64-66` and `contrib/studio-slot/README.md:55-56, 178`). They
are reviewed after Crashmageddon's first month.

| Machine | CPU | RAM | Free disk (SSD) | GPU | Network |
|---|---|---|---|---|---|
| Windows workstation (Studio, coding client, gates, capture) | minimum 6 cores; recommended 8+ | minimum 16 GB (multiplayer playtests stay manual); recommended 32 GB | minimum 100 GB; recommended 150 GB (game repo, Studio, Blender, caches) | a DirectX 11 GPU for Studio; 8 GB VRAM recommended with the asset pipeline (Blender) | wired, same LAN as the router; recommended gigabit and under 5 ms round trip |
| Linux workstation (no Studio; Studio checks on slots) | minimum 4 cores; recommended 8 | minimum 16 GB; recommended 32 GB | minimum 80 GB; recommended 150 GB | none needed; a GPU helps Blender with the asset pipeline | as above, plus a fast link to the slot hosts |
| Slot host, per slot | 6 cores | 16 GB (Studio plus a solo playtest); 20 GB for 2-player playtests | 160 GB per slot (a new slot needs 40 GB free to build) | optional; an iGPU passed in helps Studio's view and Blender's viewport | wired, same LAN |
| Slot host, extra for the host itself | +2 cores | +4 GB | +20 GB | | |

**The check:**
- It reads the core count, RAM, free disk on the install drive, GPU name and VRAM (Windows: the
  video controller list; Linux: `lspci`, plus `nvidia-smi` when present), the OS version (Windows 10
  or 11, 64-bit; Debian 13 or Ubuntu 24.04), and the router: reachable, round trip, link speed when
  the OS reports it.
- Below the minimum shows a red warning, and the user ticks "install anyway" to go on. Between
  minimum and recommended shows a yellow note. It never blocks on its own.
- The result is saved and shown on Fleet beside the machine, and `status` re-runs it.
- The thresholds live on the router (Fleet → Setup → Recommended specs, admin only, a UI control
  and a POST allow-list entry for each value), with the table above as defaults. The installer reads
  them at enrollment. The slot installer (`foundry-slot.sh`, `create-slot-lxc.sh`) uses the same
  values for its slot-host check, which today checks only free disk.

---

## 10. Users (phase 4)

### 10.1 The model

- **User:** name, role (`admin` or `user`), a login (username and password, scrypt hash), enabled,
  `roblox_user_id` (the Roblox account their slots must be signed in to, D23), "include in training
  exports" (off for every user but Victor, D15), and one or more API keys. The existing `clients:`
  keys get an `owner` (a user). Enrollment keys for a user's machines and slots are owned by that
  user. Each of these fields has a UI control on the Users page and a POST allow-list entry.
- **Projects** get an `owner` in the router (new `projects` table beside `automation_store`): the
  user who created it (D18), or the user the admin picked. A project id stays unique across users.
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
- **HTTPS-only sign-in by default (D12).** Logins go over the HTTPS listener (11436, self-signed,
  fingerprint shown, pinned by the clients). Turning users on also turns that listener on (a router
  restart, an owner step). A login on plain HTTP is refused with a link to the HTTPS address, unless
  the admin switches on "allow sign-in over HTTP" (off; UI control plus POST allow-list). 5 wrong
  tries in a row make each further try wait 30 s (as the secret store does). Sessions expire; the
  admin can end any session.
- **Home network only (D13).** The son's PC is on the home network. The router gains a client
  address allow-list (default on with users: private ranges only; the admin's own address can never
  be locked out). No port forward, ever. A VPN is a later item, only if needed.

### 10.3 What a non-admin can and cannot do

| Can | Cannot |
|---|---|
| See their own projects, sessions, queue, Inbox, alerts, usage and logs | See anything of another user's projects, sessions, chats, training data, logs, secrets or usage |
| See their own usage and agents in use, plus a shared-limit status (ok or tight) (D16) | See other users' numbers, or account details of the shared subscriptions (D16) |
| Create their own projects on the New Roblox game page (D18) | Give their projects slots or agents beyond what the admin gave their user, or raise any count |
| Use the control center and coordinator for their projects (approve, answer, reorder, pause, start) | Change router settings: backends, personas, routes, budgets, security, storage, training, TLS, users |
| Edit their projects' settings except the admin-only fields (section 6, D17) | Assign slots or agents to their user, pick personas or backends outside what the admin allows |
| Make enrollment codes and install workstations and slots for their own projects | Reach the `shared` secret group or another user's group |
| Set and rotate secret values in their own projects' groups (values stay write-only) | Use router tools that see shared data (the router SQLite and memory MCP servers, bench, Labs, Fleet hosts not theirs) |
| Set their own `roblox_user_id` and sign their slots in to Roblox themselves | Move another user's slots or change their settings (slot desktops themselves stay open on the LAN, an accepted risk, D30) |
| Move their own slots between their own projects and split their agents per project, inside what the admin gave them (D29) | Give their user more slots or agents |
| Make and revoke their own API keys, limited to their projects, never with the admin scope | Export training data: exports are an admin tool (D15) |
| Chat with the personas the admin allows | |

### 10.4 Isolation, data by data

Every row gets an owner through its project or its key. Every read that lists data filters by the
caller's user. **The admin sees everything, the son's sessions, chats and training data included,
each marked with its owner (D14); the son knows this.** The admin's views get an owner filter.

| Data | Today | Phase 4 |
|---|---|---|
| Project settings, drafts, revisions, audit | keyed by project; `/admin/api/automation/projects` unfiltered | filter by project owner |
| Coordinator sessions and messages (`cc_sessions`, `work_sessions`) | project id | filter by project owner |
| Chat threads | `actor` filter already | actor = user |
| Training episodes, datasets, capture records | project id and client id | owner column; lists filtered; **kept and tagged for every user, but an export leaves out a user's rows unless the admin ticked "include in training exports" for that user (D15)**; the archive copy to the NAS keeps everything, tagged |
| Request log, usage events | client id and project id | filter; per-user usage page with tokens, cost and agents in use; the shared-limit status is a plain ok or tight, computed from the account windows without showing them (D16) |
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

The agent assignment (8.3) takes a user as owner, by backend pool and count, the same way as a
project (D19). The user's keys get a backend allow-list from the assignment, enforced at routing
time, so a fallback never reaches a backend the user was not given; the session waits or fails with
a plain reason (D20). The son's PC gets no special rule: a local model there later is just another
backend pool the admin registers and assigns.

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
- **R2 Studio-first games and hand edits.** The son's game lives only in Studio today (D24), so the
  import is a **hard prerequisite**: his project cannot start a sprint until the import is
  approved and merged. The project's readiness shows "waiting for the Studio import".
  - `studio_gate import` (one time, on the owner's own workstation with their place open in their
    Studio): reads every script through the MCP, writes files in the project-map layout plus a
    generated `default.project.json`, lists what it did not take (models, other non-script
    instances, which stay in the place, R3), tags the scripts `FoundrySync`, and commits on an
    `import/<date>` branch. An Inbox item asks the owner to approve it; approving merges it.
  - A second run compares and reports instead of writing, so the import can be checked again before
    approval.
  - **Drift guard (D25, keep and ask):** before each push, a tagged script whose Studio source
    differs from both the last push and HEAD is a hand edit. The push leaves it alone, exports it
    to a `studio-edits/<date>` branch, and raises an Inbox item with three choices: **accept**
    (merge the branch, then push), **merge** (a fast-lane task merges it with HEAD's changes) or
    **discard** (push HEAD over it, after a confirm that names the scripts). Until the owner
    answers, sprints that touch those scripts wait; others go on. Foundry never silently overwrites
    a person's work.
  - Because the son works in Studio, this is part of his normal day, not an edge case. The template's
    "Studio sync" page explains it in plain words.
- **R3 models and non-script files.** A non-Rojo game keeps models in the place (hybrid: scripts
  in git, models in the place). The gate checks that the instances its tests need exist, and a
  sprint that changes models states it in its plan. Optional `export_rbxm` snapshots into
  `assets/models/` for history.
- **R4 seed sets the mode.** For a non-Rojo game, the seed and installer set `studio_sync`, leave out
  the `rojo=` endpoint and turn off the Rojo component and plugin step (phases 1 and 3).
- **R5 release build without Rojo.** The build check reads a place saved from Studio (or keeps the
  Rojo CLI as a build-only tool, never a plugin). Template docs say which.
- **R6 first live mcp_push run (D26).** Crashmageddon uses mcp_push. Its first run is an owner step
  on its TEST place on workstation 2: `push --dry-run`, doctor, then one real gate. If the real run
  fails, Crashmageddon's `studio_sync` switches to `rojo` (the seed keeps the Rojo pin and the
  project map ready for that), and the failure becomes a phase-5 fix before the son's game depends
  on it. Note that Crashmageddon's slots still use their own Rojo until R1.
- HTTP Requests must stay on in every TEST place (mcp_push fetches from `127.0.0.1:<bridge>`). The
  template's setup page and the slot doctor check it.

---

## 12. Git hosting per project: GitHub, a LAN Forgejo, or both (D31-D37)

The son's repo lives on his own GitHub account or on a Forgejo server Victor runs on the LAN (D31,
D32). So git hosting is a per-project setting that does not care which provider it is, and may use
both (D37). The same idea applies to Foundry-Router's own releases (12.4, D35).

### 12.1 What Foundry assumes about GitHub today

**Game repos: already plain git.** Nothing in the coordinator calls a GitHub API or opens pull
requests.

| What | Where | GitHub-specific? |
|---|---|---|
| Clone URL for a new workstation, and a deploy key or https token from the game's secret group | `[workspace] clone_url`, `repo_key_secret` (`schema.py:1436-1442`) | no; the help text's example is a GitHub URL |
| Work branch, remote, publish | `[workspace] branch`, `remote = "origin"`, `[publish] mode`, `remote`, `branch` (`schema.py:1432-1435, 1897-1900`) | no |
| Chunked pushes for big closeouts | `foundry_coordinator/pushjob.py` (GitHub's 2 GB per-push limit, `[automation] push_chunk_mb` 1500) | the default and the refusal text are tuned to GitHub; other hosts work |
| Slots | push to the slot host's private mirror; never talk to GitHub (`lane_fetch.py:15`) | no |
| AU's origin | `https://github.com/Vipast82/AnimalUprising.git` (read from the AU repo) | a choice, not code |

**Foundry-Router's own code and releases: GitHub only.**

| What | Where |
|---|---|
| Installers clone `https://github.com/Vipast82/foundry-router.git` by default (`FOUNDRY_REPO` overrides it in two of them) | `install/workstation.ps1:56`, `install/workstation.sh:70`, `install/slot.ps1:42`, `install/router.sh:33`, `contrib/studio-slot/proxmox/setup-host.sh:56`, `foundry-slot.sh:42` |
| Installers replace themselves with the router's release copy from `raw.githubusercontent.com` | `install/workstation.ps1:398`, `install/workstation.sh:332`, `install/slot.ps1:318`, `setup-host.sh:303`; the install commands the router shows: `foundry_router/machines.py:457-459` |
| `SHA256SUMS` release asset, made by GitHub Actions on a `v*` tag; updates fail closed without it | `.github/workflows/client-release.yml` (`softprops/action-gh-release`); fetched in `install/workstation.ps1:117`, `install/workstation.sh:285`, `setup-host.sh:278` |
| Client self-update reads `api.github.com/repos/<update_repo>/releases/latest` (`tag_name`) | `foundry_client/update.py:29-35`, `update_repo` default `Vipast82/foundry-router` (`foundry_client/config.py:44`), clone URL `foundry_client/setup_api.py:505` |
| Client builds (exe, AppImage) and CI | `.github/workflows/client-release.yml`, `platform.yml`, `tests-linux.yml` (GitHub-hosted Windows and Linux runners) |
| The live deploy checks out a tag fetched from GitHub | memory note *lead-guard-router-commits* |
| Third-party tools (rokit, luau-lsp, the Rojo plugin, PowerShell) download from their own GitHub releases | `install/components.toml`; these are upstream and stay |

### 12.2 The per-project setting

The `[workspace]` group grows into **Git hosting** (one card on the project settings page; every key
gets a UI control and a POST allow-list entry; the owner may change it, D17):

| Key | Meaning |
|---|---|
| `git_hosting` | `github`, `lan` or `both` (D37). `both` = one primary plus a mirror |
| `git_primary` | in `both` mode: `github` or `lan`, the remote the coordinator pushes to and the closeout waits for |
| `git_provider` | `github`, `forgejo` or `plain`, per remote. Only changes help texts, web links, the push size default and whether Foundry can create the repo |
| `clone_url` (exists) | ssh or https URL of the game repo |
| `push_url` | where pushes go, if different (empty = `clone_url`) |
| `repo_key_secret` (exists) | the deploy key (write access) or token in the project's secret group |
| `ssh_host_key` | the server's ssh host key, pinned (a self-hosted server has no public record to trust) |
| `web_url` | base URL for commit and branch links in the control center |
| `push_chunk_mb` | moves from `[automation]` to the project (GitHub 1500; a LAN server can say 0 = never chunk) |
| `mirror_url`, `mirror_key_secret`, `mirror_ssh_host_key`, `mirror_web_url` | the second remote in `both` mode |

**Both (one primary plus a mirror).** The coordinator pushes only to the primary, as today; the
closed-out sprint waits only for that push. The mirror is kept by Forgejo itself, set up by Foundry
through the Forgejo API (the router-held admin token, D36):
- primary LAN, mirror GitHub: a Forgejo **push mirror** (pushes on every update; D34's "GitHub
  mirror when the owner ticks it" is this same switch);
- primary GitHub, mirror LAN: a Forgejo **pull mirror** (fetches every 10 minutes and on a webhook
  if one is set). This is how AU or Crashmageddon could get a LAN copy without moving (D37).

Fleet and the project's Game card show the mirror's last sync; a mirror more than a day behind, or
failing, raises an alert. A failing mirror never blocks a sprint. The coordinator never pushes to both
itself (D40).

What changes in code: almost nothing in the coordinator. `pushjob.py` reads the size from the project
and its refusal patterns cover Forgejo/Gitea messages. The seed (`new-game`) and the Studio import
push to whatever `push_url` says. The New Roblox game page offers **GitHub** (repo made by the owner
on github.com, then URL and key pasted), **the LAN Forgejo** (Foundry makes the repo and its deploy
key there with the router-held admin token, D36), or **both** (the repo on the LAN plus a GitHub push
mirror, or a GitHub primary plus a LAN pull mirror). A test pushes to a local bare repo and to a fake
remote with a small size limit.

### 12.3 A git server on the LAN (Forgejo or Gitea)

- **What:** Forgejo (D32), a community-run fork of Gitea with the same API and built-in Actions. One
  instance for every user.
- **Where it runs:** its own small LXC on Victor's Proxmox host, Debian 13, like the slot and
  workstation LXCs (D33, decided). 2 cores, 4 GB RAM, 200 GB disk on storage with snapshots (AU's history
  alone has passed GitHub's 2 GB per push; the slots' copy of AU is about 36 GB). Not on the router's
  host, so a router problem and a git problem never come together.
- **LAN only:** listens on its LAN address, no port forward, registration closed. HTTPS with a
  self-signed certificate whose fingerprint clients pin (as the router does); git over ssh on a
  fixed port.
- **Accounts:** Victor admin; the son a normal user who owns his repos; per-repo deploy keys for
  workstations, no shared machine account. Victor as admin can see every repo (as D14).
- **Backups:**
  - nightly `forgejo dump` (repos, database, settings) to the TrueNAS share the training archive
    already uses, with the same one-step copy that fixed the Samba replace problem (memory note
    *training-archive-samba-replace*), keeping 14 daily and 8 weekly copies;
  - a weekly Proxmox backup of the LXC;
  - a GitHub push mirror per repo as an off-site copy, when the repo's owner ticks it (D34);
  - a restore drill as an owner step, once, after setup.
- **The installer option:** `install/git-server.sh` plus `create-git-lxc.sh` for Proxmox, the same
  shape as the slot CLI: `install | update | backup | restore | status`. It enrols with a code from
  Access → Git servers, which records the URL, ssh host key and certificate fingerprint. It keeps the
  server's admin token in the router's secret store, readable only by the router itself, never by a
  user key. Fleet shows the version, disk use and last backup; an old backup raises an alert.
- **When it is down:** sessions keep working on local commits; closeouts wait in the push wait and
  retry, as they do today when GitHub is slow.

### 12.4 Foundry-Router's own release source: `github`, `local` or `both` (D35)

Releases stay on GitHub. The plan only makes the other choices possible; nothing moves.

**The setting.** Setup → Releases (admin only; every value gets a UI control and a POST allow-list
entry):

| Key | Meaning |
|---|---|
| `release_source` | `github` (default), `local` or `both` |
| `release_order` | in `both`: which one installers and updates try first (`github` or `local`) |
| `release_github_repo` | `Vipast82/foundry-router` (today's hardcoded value) |
| `release_local_url`, `release_local_repo` | the LAN Forgejo and its repo (for example `foundry/foundry-router`) |
| `release_local_fingerprint` | the Forgejo certificate fingerprint clients pin |

**Who reads it** (corrected with R5b, v0.181.363):
- the code the workstation and slot installers clone (`workstation.ps1`, `workstation.sh`, `slot.ps1`,
  `setup-host.sh`, `foundry-slot.sh`): they take the source from the router's enrollment answer and keep
  `FOUNDRY_REPO` as an override;
- the client update check and Update now (`foundry_client/update.py`, `selfupdate.py`), whose
  `update_repo` became a source list sent by the router;
- the Setup wizard's clone URL (`setup_api.py`).

**What stays on GitHub, and why:**
- the router's own installer (`router.sh`) and the live deploy's tag fetch. The router is what names the
  LAN server, its certificate and its account. Reading its own code through them would let a mistake
  there, or that server, change the router itself. The price: while GitHub is down the router cannot be
  updated;
- the install commands the router shows, and each installer's first script with its `SHA256SUMS`. The
  git server asks for a sign-in (D69), and an account never goes into a command someone copies. So a new
  machine cannot be installed from nothing while GitHub is down;
- the git server's own installer and updates (it is never installed from itself).

Forgejo serves the same shapes as GitHub:
- `/releases/download/v<ver>/SHA256SUMS`;
- `/api/v1/repos/<owner>/<repo>/releases/latest` with `tag_name`;
- raw files at `/<owner>/<repo>/raw/tag/v<ver>/<path>`.

So one small source layer covers both.

**Publishing.**
- `github`: as today, GitHub Actions on a `v*` tag.
- `both`: GitHub Actions as today, plus a **release copy** job. Forgejo pull-mirrors the code and
  tags. The router (or a Forgejo Action on a LAN runner) copies the GitHub release's files
  (`SHA256SUMS`, the exe, the AppImage) to a Forgejo release with the same tag. The files are
  identical, so their sums match. In `both`, the LAN files are copies of GitHub's build (D38).
- `local`: Forgejo Actions builds and publishes. The workflow's `action-gh-release` step needs a
  Forgejo release step, and the Windows client build needs a Windows runner on one of Victor's
  machines (GitHub's hosted runners go away). This is the expensive part, and only `local` needs it.

**Trying one, then the other (`both`).** Installers and the client try `release_order`'s first
source. If it cannot be reached, they try the second and log a warning. When both can be reached,
the installer also compares the two (the tag's commit) and stops on a difference (D39, decided). While
GitHub is down the LAN copy alone counts only for a release signed by a pinned key (v0.181.365); then an
enrolled machine can still update.

**Trust.** Today the files and their `SHA256SUMS` both come from GitHub. Signing releases (for
example with minisign, the public key shipped in the installer) makes the source not matter. It is
recommended before `local` is ever used.

---

## 13. Moving AU onto the kit without breaking its live sprints

Rules for every step:
- No change in what AU's sessions see or what its checks do. **Golden tests:** before the move,
  record the AU adapter's outputs on fixed fixtures (implement, repair and closeout prompts, verify
  rows, required checks, session permissions, readiness rows, `studio_gate calls --dry-run` plans,
  the settings the UI shows). After the move they must be byte-identical.
- Old module paths and `[animaluprising]` keep working until AU's settings change on purpose.
- Deploy only in a sprint gap: run the Lead-case check, read it, then deploy (memory note
  *deploy-after-lead-check*). Never restart the live stack from a planning or build session.
- Phases 2 and 4 change shared router code AU depends on (leases, slots, logins). Both ship with
  their switch off (`agent_leases.enforce`, users off). AU keeps working exactly as today until Victor
  turns them on.
- AU repo changes only through AU sprints Victor approves, queued after owner testing ends (phase 7):
  - `AU-KIT-1`: replace AU's copies of kit tools that are identical.
  - `AU-KIT-2`: move AU's `AU_*` env names to read `game.toml`, keeping `AU` as the prefix.
  - `AU-KIT-3`: adopt the split rules (core from the kit, AU sections into `GAME_RULES.md`).

  Each is optional; AU works without them.
- AU keeps its `au-` agent and skill names through `agent_prefix = "au-"`.

---

## 14. Phases, in release order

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
| 1.8 | `new-game` seed command (7.1); the Git hosting card (12.2: `git_hosting`, `git_primary`, `git_provider`, `push_url`, mirror keys, `ssh_host_key`, `web_url`, per-project `push_chunk_mb`), so the seed and closeouts push to GitHub or any other git host |
| 1.9 | Slots for any game: `game_push_url`, the `slot_blender.py` hardcoded `/work/AnimalUprising`, `GAME_*` env and `SLOT_PROJECT` in the slot image (`AU_*` still read); slot image release bump (Fleet warns until slots are rebuilt) |

Two parallel build sessions fit: 1.1-1.3 + 1.9 (adapter and slots) and 1.4-1.8 (template, skills,
seed). The template test (section 5, item 8) joins them at the end.

### Phase 2: sharing one router between coordinators

| Item | What |
|---|---|
| 2.1 | Slot pool and **Assign to** (8.2): release order, document move, key narrowing, reseed, slot doctor, `SLOT_PROJECT` guard |
| 2.2 | Agent assignments and leases (8.3): Access → Agent assignments, lease API, coordinator asks first, budget-rule backstop, closed backends, `agent_leases.enforce` off by default |
| 2.3 | Control center: game chips and the All games view (8.5) |

2.1 and 2.2 touch different files and can be built in parallel. 2.3 can follow Crashmageddon's start.

### Phase 3: the workstation installer (9.2)

One command per OS with the OS chosen at Add workstation (D27), the spec check and its router
thresholds (9.4, also used by the slot installer), components from the project, picked ports, the
one-user-per-machine refusal (D28), the Linux no-Studio rules (main slot, hold timing work),
non-admin enrollment wiring (finished in phase 4).

### Phase 4: users (section 10)

| Item | What |
|---|---|
| 4.1 | Users, roles, logins, cookie sessions for `/ui`, HTTPS logins, try limits, address allow-list; migration of everything to Victor |
| 4.2 | Owners on projects, keys, machines, slots and secret groups |
| 4.3 | Route classification with the "every route classified" test |
| 4.4 | Data filters (10.4) and the cross-user refusal test |
| 4.5 | Users page (admin), My account page, menus that show only what the role may use, `admin_only` schema fields |
| 4.6 | Per-user agent assignments (by backend pool and count) and backend allow-lists (10.5); a user's projects draw only from the user's row |
| 4.7 | New Roblox game page for every user, projects owned by their creator, no self-granted resources (7.2, D18) |
| 4.8 | Non-admin enrollment codes for workstations and slots |
| 4.9 | Slots given to users; one Roblox account per user: `roblox_user_id`, sign-out on a cross-user move, the slot doctor's account check, the "needs sign-in" Inbox item (8.2, D23) |
| 4.10 | Slot desktops stay open (D30); the optional per-slot VNC password switch, off by default, gets a UI control and POST allow-list entry; the owner's own slot moves and per-project agent split (D29) |
| 4.11 | Training exports leave out users not ticked (D15); per-user usage with the ok/tight status (D16) |

Security work: an independent security review before the gate, and the switch stays off until
Victor has made the son's user.

### Phase 5: Rojo-free completion (section 11: R1, R2, R3, R5)

The Studio import and the drift guard first (R2: the son's game cannot start without them, D24),
then slot mcp_push, model checks and a release build without Rojo. Phases 4 and 5 touch different
code and can be built in parallel.

### Phase 5b: the LAN Forgejo server (12.3)

`install/git-server.sh` and `create-git-lxc.sh` (Forgejo in its own LXC, D32, D33); Access → Git
servers (enrolment, URL, ssh host key, certificate fingerprint, the admin token kept by the router);
repo and deploy-key creation from the New Roblox game page (D36); `both` mode with Forgejo push and
pull mirrors set up through the API, and the mirror-lag alert (12.2, D37); nightly backups to the NAS
for every repo with an alert when one is missing; the GitHub push mirror per repo when its owner
ticks it (D34); Fleet status. Needed before the son's game only if his repo goes on the LAN; it can
be built beside phases 4 and 5.

### Phase 6: kit upkeep

`kit.lock` and `kit upgrade`; playbooks and runbooks; router, bench and doc wording
(`protocolbench`, `evalharness` sample, placeholders).

### Phase 7: AU on the kit

`AU-KIT-1..3` sprints (owner-approved, after owner testing); AU's deployed settings move to
`[roblox]` and the kit module paths; the 35 test files that only use `animaluprising` as a fixture
name move to `my-game`; the shims stay one more release, then go.

### Phase 8: the release-source setting (12.4, D35; nothing moves)

Release signing; Setup → Releases with `release_source` = `github` (default), `local` or `both`; one
source layer read by the router's install commands, the installers, the `SHA256SUMS` check, the
client update check, the Setup wizard and the live deploy; try-first-then-second with the sums
compared when both answer (D39); the release copy job for `both` (D38). Shipped with `github`
selected, so nothing changes until Victor picks another. `local` (Forgejo Actions with a Windows
runner) is built only if he ever selects it. This phase comes after phase 5b and does not hold up any
game.

Built so far: v0.181.356 (the installers check the files they download against `SHA256SUMS`, before
any signing) and **R1, v0.181.357** (the router side: Fleet → Setup → Releases, `releases:` in the
router's config, `release_source.py`, the open `GET /v1/foundry/release-source`, Check sources, and
the router's install commands and Client tab reading the source layer, the same bytes as before with
the default config). In R1 only GitHub with the default repository can be saved or take effect:
`local` and `both` answer 409 `not_ready` (D67), and so does another `release_github_repo` (the
parent, 2026-12-18: the installers and the Foundry Client still name the default repository, so a
machine would take its first script from one repository and the rest from the other). D68's typed
confirm applies from the release that makes the installers and the client follow the repository
(going back to the default needs none).
A config restore or import never changes `releases:`, and a save needs admin protection (or users)
on when it saves anything but the defaults.
**R2a, v0.181.358** (Victor, 2026-12-18: "Two steps"): the release workflow signs `SHA256SUMS` and
the new `ASSETS.SHA256SUMS` when the secret `FOUNDRY_RELEASE_SIGNING_KEY` exists, `SHA256SUMS` gains
`install/router.sh`, `contrib/studio-slot/proxmox/foundry-slot.sh` and an `@commit` line, every
installer carries the signature check with no key pinned (nothing changes), and Check sources shows
whether a release is signed and by which key. The owner steps (making the key, the secret, handing
over the public line) are in docs/RELEASE_SIGNING.md. **R2b, v0.181.365** pins the public key in
every installer, the Foundry Client and the router, and sets `SIGS_FROM` to its own release; releases
before it keep installing with their own installers. The release job stops when it cannot sign with a
pinned key (no continue-on-error), and a release before `SIGS_FROM` counts as unsigned (it stops unless
`FOUNDRY_ALLOW_UNVERIFIED=1` by hand, never under `-Unattended`). The key pair was generated by a
Claude session at Victor's request, without displaying the private half; he stores the secret himself.
**R3, v0.181.359** (D38; Victor, 2026-12-18: the installer raises Forgejo's attachment limit): the
router copies a GitHub release (its code as a pull mirror, its release and files) to the LAN git
server the local fields name, once that server is enrolled: "Copy now" on the Releases card, or
every hour with `release_copy_auto` (off). It copies and never rebuilds: every file is checked
against GitHub's size and `ASSETS.SHA256SUMS`, both sums files against their signatures, and
`SHA256SUMS` goes last, so a LAN release that has it is complete. git-server.sh sizes `[attachment]
MAX_SIZE` to the release's largest file. Nothing reads the LAN copy until R4 and R5.
**R4, v0.181.361**: the Foundry Client's release check, Update now and Setup read the router's list
(`GET /v1/foundry/release-source`; not the relay-key route of the draft, the open one R1 built). A LAN
copy counts only from a list read over pinned https (`client.router_https`, `router_fingerprint`);
every source that answers must name the same commit; another certificate stops; the LAN copy alone
needs a signature by a pinned key. With GitHub only nothing changes. Still GitHub only in effect:
`both` can be saved after R5 (R5a: the read-only account, D69; R5b: the installers).
**R5a, v0.181.362** (D69): the router makes the read-only release account on the LAN git server
(Forgejo 16 or newer), tries its token against that server before it stores it and every day after,
and can hand it out with the release source over its own TLS only, to callers with a Foundry key or an
enrolment code.
**R5b, v0.181.363**: `both` can be saved and takes effect, after a clean Check sources of the running
release (which signs in with the read-only account). The workstation and slot installers and
`foundry-slot update` read the list the router gave them over pinned https, through one shared block
(`install/release-fetch.py`), by the same rules as the client. Still GitHub only: the commands the router
shows and each installer's first script (the LAN copy needs a sign-in, and no account goes into a
command), the git server's installer, `router.sh` and the deploy's git fetch.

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
  write; login try limits; plain-HTTP login refused while the switch is off; sessions end on
  disable; migration gives everything to the admin; a user's new project gets no slot or agent
  beyond the user's row; an export leaves out an unticked user's rows.
- **Slot accounts** (phase 4): a cross-user move wipes the sign-in volume; the doctor refuses a slot
  signed in to the wrong Roblox id (fake MCP answer); the Inbox item goes to the new owner only.
- **No Rojo** (phase 5): mcp_push against the fake Studio in a slot layout; import round trip (place
  → files → push = no change); a hand edit is kept and exported, never overwritten; accept, merge
  and discard each do what they say.
- **Git hosting** (phases 1 and 5b): seed and closeout push to a local bare repo and to a fake remote
  with a small size limit (chunking follows `push_chunk_mb`); a wrong pinned ssh host key stops the
  push with a plain reason; the git-server installer's backup and restore round trip on a test repo.
- **Release source** (phase 8): with `github` nothing changes (the install commands and the update
  check are byte-identical to today); in `both`, a fake first source that is down falls back to the
  second with a warning; two sources whose `SHA256SUMS` differ stop the install; a deploy whose tag
  points at different commits on the two remotes stops.
- **Mirrors** (phase 5b): a fake Forgejo API sets up push and pull mirrors; a mirror a day behind
  raises the alert; a failing mirror never blocks a closeout.
- **Spec check** (phase 3): fake machine facts below, between and above the thresholds give red,
  yellow and none; the check never blocks on its own.
- The 15 tests that pin AU defaults (Appendix A.3, kind c) change in the same commit as the code.
- Gate as today: tests minus coordinator, then the coordinator tests in two halves, one gate at a
  time, own short `--basetemp`, full output kept (memory notes *gate-split-40-min-cap*,
  *parallel-pytest-basetemp*, *keep-full-test-output*). Passed work is not re-run
  (*never-rerun-passed-work*).
- No test touches the live coordinator, router, slots or AU repo. The live tests are owner steps,
  last (memory note *owner-steps-last*).

---

## 15. Order of work, and when each game starts

1. **Phase 1** (two parallel build sessions), then **phase 2.1 + 2.2** (two parallel sessions).
2. **Crashmageddon's owner steps** (last, Victor): repo and experiences under his account (D7),
   secrets, workstation 2 install (OS chosen there; Windows gives it its own Studio), slot
   assignment (for example 2 Crashmageddon / 1 AU), agent assignment (for example AU 1 Claude,
   Crashmageddon 3 Claude), turn on `agent_leases.enforce`, the first live mcp_push run (dry run, doctor,
   one gate; Rojo if it fails, D26), approve the Sprint Manager's first queue.
   **Crashmageddon starts here.**
3. **Phase 3, phase 4 and phase 5** (4 and 5 in parallel; phase 3 is small; in phase 5 the import
   and drift guard come first).
4. **The son's owner steps** (last):
   - Victor: turn users on (HTTPS listener and a router restart, in a sprint gap after the Lead
     check), make the son's user, give it slots and agents.
   - The son: sign in, set his `roblox_user_id`, create his project on the New Roblox game page
     ("The game lives only in Studio"), put his secrets in his project's group, install his workstation,
     run the Studio import and approve it (D24), sign his slots in to his Roblox account when the
     Inbox asks.
   - His repo: on his own GitHub account, or on the LAN git server if Victor runs one (D31, section 12).

   **The son's game starts here.**
5. **Phase 2.3, phase 6**, then **phase 7** after AU's owner testing ends. Phase 5b whenever
   Victor wants the LAN Forgejo (before the son's start if his repo goes there), then phase 8.
   After a month of good Forgejo backups, revisit AU and Crashmageddon's hosting (D37): a LAN pull
   mirror (`both`) is the small first step.

**Not needed for Crashmageddon's start:** users, the All games view (the Inbox already covers every
project), the New Roblox game page, kit upgrade, slot mcp_push, the Studio import, the new installer
command, AU's move onto the kit, test renames, remote lanes.

### Owner steps (Victor, last)

The steps that so far lived only in release notes, in one order. Each runs after the autonomous
work, in a sprint gap after the Lead check. The release that added each step is in brackets.

1. **mcp 1.30 in the live venv** [v0.181.277]. `requirements.txt` pins `mcp>=1.30,<2` and
   `pydantic==2.11.10`. In the venv the live stack runs from (the deploy checkout's), run
   `pip install -r requirements.txt`, then restart the Foundry Client. The gates ran on mcp 1.30.0.
2. **Push the release before anything enrols** [v0.181.300, v0.181.332]. The slot, git server and
   workstation installers download their scripts from the GitHub tag of the router's version and
   check them against that release's `SHA256SUMS`. Deploy the router, push its tag, wait for the
   release files, then enrol.
3. **Recommended specs** [v0.181.312]: Fleet → Setup → Recommended specs. Check the values before
   adding machines: installers read them at enrolment, and the Access → Machines command for a new
   slot passes them to `create-slot-lxc.sh` when they differ from the defaults [v0.181.337].
4. **Agent assignments, then enforce** [v0.181.309, v0.181.310, v0.181.320]: Access → Agent
   assignments. Add a row for every project (or its owner) in every group it uses first. Only then
   tick **Enforce the assignments** (`agent_leases.enforce`). With enforce on, a project with no
   row gets 0 agents; the page names such projects and asks before it saves.
5. **Each slot game's TEST place** [v0.181.308]. Before **Assign to** moves a slot to a game, the
   place the slot opens for that game must exist with Game Settings → Security → Allow HTTP
   Requests on. The reseed's `foundry-slot doctor` checks the open place and HTTP requests.
6. **`setup-host.sh --repair` on every slot host** [v0.181.324, v0.181.329]. As root in each slot's
   LXC, one at a time, Enter at the code question. It installs the new `foundry-slot`
   (`reseed --signout` and the account check from v0.181.324, `doctor --sync mcp_push` from
   v0.181.329). An older one stops a cross-user reseed and skips the mcp_push checks.
7. **Slot image updates** [v0.181.329, v0.181.337]. `foundry-slot update` on each slot (or
   `python -m foundry_coordinator slot-keep <project> image --yes --slot <id>` from the
   workstation). Fleet says when a slot's image is older than the last release that changed it
   (now v0.181.337).
8. **The LAN git server** [v0.181.332, v0.181.333]: follow `docs/INSTALL_GIT_SERVER.md` (the LXC,
   enrolment on Access → Git servers, the NAS folder for backups). Step 2 comes first.
9. **The first real Forgejo run** [v0.181.333]. Forgejo's API was tested only against a fake
   server. Make one test game on the New Roblox game page with its repo on the LAN server, then
   check the repo, its deploy key, the first seed push, and one mirror with **Sync now**.
10. **Forgejo users** [v0.181.339, D47]. Nothing to make by hand: a user's first LAN repo makes
    their Forgejo user, with sign-in prohibited. Only for a user who should sign in to Forgejo:
    in Forgejo, Site administration → User accounts → edit the user, allow sign-in and set a
    password (Foundry keeps none).
11. **Old Forgejo admin tokens** [v0.181.332, D53]. Each enrolment (and each failed try) leaves a
    `foundry-router-<date>` token in Forgejo. Sign in to Forgejo as its admin, Settings →
    Applications, and delete all but the newest (the router holds the newest; removing a git
    server on Access → Git servers leaves its token working too). Never edit Forgejo's database.
12. **The shared coordinator SSH key** [v0.181.337, D44]. One key,
    `~/.foundry-coordinator/ssh/id_ed25519` on the coordinator's PC, reaches every slot: a leaked
    key reaches every slot. Keep it on the coordinator only; never copy it to a user's machine.
    A user's workstation has its own, limited key (D73).
    Access → Machines → Workstations → **Remove** takes a PC's key off every slot within 5
    minutes.

---

## 16. Risks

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
| Two coordinators overspend before enforcement is on | until `agent_leases.enforce` is on, Victor keeps each coordinator's local caps summing to 5 |
| A slot moves while a gate runs | the old coordinator refuses; `SLOT_PROJECT` guard on the host; force only when the host is idle |
| A slot moved to the son keeps Victor's Roblox sign-in (or the reverse) | the cross-user reseed wipes the sign-in volume first; the doctor checks the signed-in id at every start (D23) |
| Anyone on the home network opens a slot desktop and uses the Studio signed in there, with that user's Roblox account | **Accepted risk (D30).** Desktops stay open on the LAN. The router and slots stay LAN-only (D13); a VNC password is an optional switch, off by default |
| A slot waits for a sign-in nobody sees | the Inbox item goes to the new owner, and the slot shows "needs sign-in" on Machines and Fleet |
| A slot cannot open a TEST place | the slot doctor checks the place opens with the owner's own account |
| A user creates many projects to get more resources | projects get nothing of their own; everything comes from the user's row, which only the admin changes (D18) |
| The son's game starts before its code is in git | the import is a readiness block: no sprint until it is approved and merged (D24) |
| The son's hand edits and Foundry's pushes fight every day | the drift guard asks; sprints touching an unanswered script wait; the template explains the flow (D25) |
| Turning users on needs a router restart (HTTPS listener) that locks the secret store | an owner step in a sprint gap after the Lead check; unlock right after |
| A session publishes to the wrong experience | never-publish and TEST-only ids per project; the gate, push and scripted calls read the open place first and use only the TEST place (a slot: its own place), LIVE never (v0.181.367); `roblox_cloud.py` reads `game.toml`; publish denies stay |
| A non-Rojo developer's Studio edits are overwritten by a push | the drift guard (R2) keeps them and asks |
| mcp_push has never run against a real Studio | first live run as an owner step on a TEST place with dry run and doctor first (R6) |
| Kit and game drift apart | `kit.lock` and `kit upgrade` (phase 6) |
| AU names hide in core code | phase 1 core fixes; a test greps core packages for `au-` and `AU_` outside the AU package |
| The LAN git server loses its disk | nightly dumps to the NAS (14 daily, 8 weekly), a weekly Proxmox backup, an optional GitHub mirror per repo, a restore drill once; Fleet alerts on a missing backup |
| The LAN git server is down | sessions keep committing locally; closeouts wait in the push wait and retry |
| A self-hosted server is impersonated on the LAN | pinned ssh host key and certificate fingerprint per project; a mismatch stops the push |
| A push to a host with a different size limit is refused | per-project `push_chunk_mb`; refusal patterns for each provider |
| A mirror falls behind and nobody notices | the last sync shows on Fleet and the Game card; over a day behind, or failing, raises an alert |
| The first push mirror of a big repo to GitHub hits the 2 GB per-push limit | a big repo starts with a GitHub primary and a LAN pull mirror, or its first GitHub push is chunked by the coordinator before the push mirror is switched on |
| In `both`, one release source serves different files | the installer compares both `SHA256SUMS` when both answer and stops on a difference; release signing (12.4) |
| The router-held Forgejo admin token leaks | it lives in the router's secret store, readable only by the router; never in a user key, a page or a log; rotate from Access → Git servers |
| One router serves everything | as today; nothing new. Its restart also locks the secret store, so every game waits for the passphrase |

---

## 17. Decisions

### 17.1 Decided by Victor (2026-12-13)

| # | Question | Answer |
|---|---|---|
| D1 | Where the starter template lives | Inside Foundry, `kits/roblox/template/` |
| D2 | A day-one alias over the AU adapter? | No. Wait for the real kit; Crashmageddon starts on the real `roblox` adapter |
| D3 | Slots | Assignable per project from the UI, in any split, also to another user's project, whenever a slot is free |
| D4 | Workstation | One easy installer for Windows or Linux, every component, several clients and users |
| D5 | Claude split | Agents assigned per project or per user from the router, by backend and count, enforced across coordinators |
| D6 | Strata's local stream | Covered by D5: local agents assigned like any backend |
| D7 | Crashmageddon's experiences | Under Victor's personal account (his slots use his own account, D23, so no extra access step) |
| D8 | Rules | Kit core rules (general lessons plus the coordinator amendment); each game adds its own |
| D9 | Coding client | OpenCode only, as a per-project setting |
| D10 | Asset pipeline | On from the start for Crashmageddon (Blender, Media_Gen, asset judge) |
| D11 | First queue | The Sprint Manager drafts it from Victor's design notes; Victor approves |
| D12 | Sign-in on the LAN | HTTPS-only by default; plain HTTP login only if Victor switches it on |
| D13 | The son's network | His PC is on the home network only; a VPN later only if needed; never a port forward |
| D14 | Admin visibility | The admin sees the son's sessions, chats and training data, marked as his; the son knows |
| D15 | The son's training data | Kept and tagged; left out of exports unless Victor ticks his user |
| D16 | Non-admin usage view | Own usage and agents in use, plus a shared-limit ok/tight status; nothing of other users' numbers or account details |
| D17 | Admin-only settings | Slots, agent assignments, allowed personas and backends, router endpoints, never-publish ids, publish mode; the owner may change the rest |
| D18 | Who creates projects | **Users too.** Non-admins create their own projects on the New Roblox game page; those projects get only the slots and agents given to that user; nobody grants themselves resources; the admin sees all projects |
| D19 | The son's local agents | Assigned to his user from the backend pools and counts, like D5; no special rule for any machine; a local model on his PC later is just another pool Victor can register and assign |
| D20 | Fallback outside an assignment | Always blocked; the session waits or fails with a clear reason |
| D21 | Lead, reviewer, helper calls | Not counted against assignments; backend stream limits still bound them |
| D22 | Forcing a slot | Allowed with a confirm, once the slot host shows idle and the old coordinator is offline |
| D23 | Roblox accounts on slots | **One per user.** Victor's slots use his account, the son's use the son's; a move between users needs the slot signed in to the new user's account (doctor check plus an Inbox item; the user signs in themselves); within one user slots move freely |
| D24 | The son's game today | Lives only in Studio; the Studio import (R2) is a hard prerequisite for his first sprint |
| D25 | Studio hand edits | Keep and ask: detect, export to a branch, Inbox item to accept or merge |
| D26 | Crashmageddon's Studio sync | mcp_push, dry run and doctor first; Rojo if the first real run fails |
| D27 | Workstation OS | Selectable in the installer (Windows or Linux), with a recommended minimum spec per OS (and for a slot host) that the installer checks and warns about |
| D28 | Users per machine | One user per machine; ports still picked automatically |
| D29 | Moves within one user | The user moves their own slots between their own projects and splits their agents per project, inside what the admin gave them; granting resources to a user stays admin-only |
| D30 | Slot desktops | **Stay open on the LAN** (not the recommendation); accepted risk recorded; an optional VNC password switch, off by default |
| D31 | The son's repo | His own GitHub account, or a self-hosted git server on the LAN (Gitea or similar) Victor may run; git hosting becomes a provider-agnostic per-project setting (section 12) |
| D32 | LAN git server | Forgejo |
| D33 | Where it runs | Its own LXC |
| D34 | Off-site copy | A NAS backup for every repo, plus a GitHub mirror per repo when its owner ticks it |
| D35 | Foundry-Router's releases | Stay on GitHub for now. The release source becomes a setting: `github` (default), `local` or `both` (publish to both; installers and updates try one, then the other). Make it possible; move nothing now |
| D36 | Repo creation | Yes: the New Roblox game page creates the repo and deploy key on the LAN Forgejo with a router-held admin token |
| D37 | AU and Crashmageddon hosting | Stay on GitHub for now; revisit after a month of good backups. Per-project git hosting may be GitHub, LAN or both (one primary plus a mirror) |
| D38 | Release files in `both` | The LAN release files are copies of GitHub's build; a LAN build only if `local` is ever picked |
| D39 | Differing hash files in `both` | Stop the install |
| D40 | Who keeps a project's mirror in `both` | Forgejo (push or pull mirror, set up by Foundry); the coordinator pushes only to the primary |
| D41 | The Studio import's tags (2026-12-15) | Kept as built in v0.181.328: the import tags nothing in Studio; the first push after the import lands adopts the scripts that equal HEAD (an import nobody approved can never make a push delete scripts) |
| D42 | Merging a Studio hand edit (2026-12-15) | Kept as built in v0.181.327: a plain three-way git merge at the next safe point; a conflict goes back to the owner (not a fast-lane coding task) |
| D43 | Leaving a user's rows out of training exports (2026-12-15) | Time-bounded: a user's rows stay out only for the time that user owned the project or key; after it moves to an admin or a ticked user, later rows follow the new owner. Rows from a left-out period stay out for good, rebuilt datasets included. Nothing is deleted (v0.181.331, replacing v0.181.326's left-out-for-good by name) |
| D44 | Signing in a user's slots (gap audit, 2026-12-15) | One shared coordinator SSH key for every slot; the router decides which user may use which slot. The key never leaves the coordinator and is never handed to users; every slot command is checked on the coordinator side against the slot's assigned owner and project before it runs; moves and assignments are logged. The docs say plainly that a leaked key reaches every slot. (Recommended instead: a per-slot key scoped by command=.) |
| D45 | Personas per user (2026-12-15) | An admin-set allowed-persona list per user, enforced on that user's keys. Users get no operator chat |
| D46 | Calls with a user's key and no bound session (2026-12-15) | They count against the user's agent number |
| D47 | Forgejo users (2026-12-15) | Made automatically on the user's first LAN repo, with login prohibited; the admin enables login. Replaces the owner step of making them by hand |
| D48 | A failed reseed (2026-12-15) | Kept as built in v0.181.308: the slot stays on the new project in "error" and the reseed is retried every 30 minutes (section 8.2 step 5 said it goes back unassigned) |
| D49 | Windows slots (2026-12-15) | Brought to parity with Linux slots (MCP push, the drift guard, per-user slots, the slot work of the gap releases) in their own release or releases after the gap fixes, with the same reviews and gates. (Recommended instead: AU and legacy only.) |
| D50 | `capture/records?include_users=1` (2026-12-15) | Admin keys only |
| D51 | Turning users on with no Foundry-MCP token (2026-12-15) | Refused: users on needs a Foundry-MCP token |
| D52 | The Media_Gen client component (2026-12-15) | Router-side only: section 9.2 item 3 installs nothing for Media_Gen |
| D53 | Old Forgejo admin tokens left by each enrolment (2026-12-15) | Documented for manual removal (the admin's Settings → Applications); no direct database edit |
| D54 | Agent leases (2026-12-15) | Kept as built in v0.181.310: leases are kept in the router's SQLite and renewed by a 2-minute tick, not carried by the session heartbeat (the risk in section 16 is still covered) |
| D55 | The bench and honesty eval prompts (2026-12-15) | Left unchanged (they name AnimalUprising; changing them would change every stored score's prompt) |
| D56 | What docs/KILO.md describes (2026-12-15) | The fresh-install default; live routing is set in the UI. Live personas and routes are not touched |
| D57 | A generic session id resumed after a gap (gap audit item 37, 2026-12-16) | Keep excluding: no 24 h gap cut. A session that continues a left-out session stays out of training exports |
| D58 | A probe on a spare Windows VM before W2 (2026-12-16) | Skipped. A Windows slot's Studio MCP runs through a relay in the Foundry Client (in the signed-in Studio session), not as a server started over ssh |
| D59 | The Windows slot's accounts (2026-12-16) | A second, non-admin Windows account runs Studio and holds the owner's Roblox sign-in (the owner's desktop for signing in). The admin account that ssh logs in to is for upkeep only |
| D60 | Who runs a Windows slot's lanes and its gate pipeline (2026-12-16, after v0.181.345 named the risk) | A third, non-admin Windows "lanes" account runs the lanes client and the gate's pipeline (the game copy's tools). The admin ssh account is for upkeep only. Built in W3's second half: the installer makes it part of the setup and the owner steps, and the docs that state the risk change with it |
| D61 | How a Windows slot changes users (2026-12-16) | Reset on owner change. The elevated reseed logs the Studio account off, sets a fresh random password for it (the old Credential Manager entries become unreadable), removes Roblox's sign-in and AutoSave files from its profile, and locks the lane store and the other games' copies against that account. The password goes into the router's secret store; Access → Machines shows it only to the slot's new owner and admins; it is never logged or put in an Inbox item. Built in W3's second half: v0.181.348, which keeps refusing a Windows slot's move to another user until D62 is built (Victor, 2026-12-17: "A") |
| D63 | http or https for a Windows slot (2026-12-17, finecomb A-H3 part 2) | **Allow http** (Victor; against the recommendation to require https). A Windows slot keeps working with an http router. The LAN risk is written plainly in INSTALL_SLOTS.md, WINDOWS_SLOT_RUNBOOK.md and the Machines page's Windows hint: on http a LAN peer can fake the key task's answer and get admin ssh on the slot, and the slot key travels unencrypted; https with a pinned fingerprint closes both. Everything that works without https is still fixed (v0.181.351: the release string checked before it goes into the download URL). |
| D64 | Which Studio MCP tools a lane session gets (2026-12-17, finecomb B-03) | **An allow-list** (Victor: "To minimize context usage, only tools that the agent needs should be given."). Lane sessions get only the Studio MCP tools their work needs; tools that take a file path are limited to the game copy; gate and owner sessions keep what they need. The docs name each lane tool's reason. In v0.181.351 if it fits, else the release right after. **Design** (Victor 2026-12-17: "One list for the account"; built in v0.181.352): lane agents and the gate's pipeline both run as the lanes account (D60), so the relay cannot tell them apart; it enforces ONE list for every relay session, the gate's tools plus the lanes' (`foundry_client/mcp_relay.py` TOOLS: community execute_luau, solo_playtest, multiplayer_playtest, eval_server_runtime, eval_client_runtime, get_runtime_logs, capture_screenshot, get_connected_instances, get_request_status, set_device_simulator; official execute_luau, get_studio_state, get_console_output, list_roblox_studios, start_stop_play). Any other tools/call is answered by the relay as an error and never reaches the server; tools/list and initialize answers show only the list; only the methods a tool session needs pass; the relay forwards what it parsed. Arguments that name a file must be inside the slot's game copy (no listed tool takes one). An agent's Kilo asks for the tighter lane list (`--profile lane`: without the official execute_luau), which cuts context only and is not a security line. execute_luau stays, so Luau can still do what a plugin's Luau can (written as an accepted risk in INSTALL_SLOTS.md, v0.181.354: the gate needs it; the reopen opens only the slot's own place); refusals reach the Lead through `foundry-slot status` (relay-tools line), the board, an event and Fleet. |
| D65 | Rojo on 127.0.0.1 answers any local account (2026-12-17, finecomb B-12) | **Accept for the pilot** (Victor). It stays a Low risk for the pilot; the real fix is decided in D62, before moves between users open. |
| D66 | Release signing for phase 8 (2026-12-18, PHASE8_DESIGN_DRAFT decision 1) | **SSH signature, key in GitHub** (Victor: "SSH key in GitHub (Recommended)"). CI signs `SHA256SUMS` with `ssh-keygen -Y sign -n foundry-release`; the private key is a GitHub Actions secret; installers and the client check with the pinned public key (`ssh-keygen -Y verify`, Python Ed25519 in the client). Making the key and storing the secret are owner steps: no session makes, reads or stores it. Releases made before the key exists still install (unsigned is not a lock-out); when unsigned releases stop being accepted is stated in the signing release's notes |
| D67 | Saving `release_source = local` before local publishing exists (2026-12-18, decision 2) | **Keep `local` refused** (Victor: "Keep 'local' refused (Recommended)"): a save answers 409 `not_ready` until Forgejo Actions with a Windows runner is built (not planned) |
| D68 | Changing `release_github_repo` from its default (2026-12-18, decision 3) | **Typed confirm** (Victor: "Typed confirm (Recommended)"): the save needs the new repo name typed again; admin only, never the operator chat |
| D69 | How machines read the LAN release copy, with Forgejo's `REQUIRE_SIGNIN_VIEW = true` (2026-12-18) | **A read-only account** (Victor: "Read-only account (Recommended)"). `REQUIRE_SIGNIN_VIEW` stays on. The router makes a Forgejo user for releases only: restricted, not an admin, no repositories or organisations of its own, a random password nobody keeps (Forgejo's `prohibit_login` would also block git with a token), read access to the release mirror only, and a token with the `read:repository` scope only. That token is handed out with the release source; it opens only a copy of the public GitHub repository. The router's admin token is never handed out. The router checks against the real server that the token is refused on another repository, the user list and any write, and hands out nothing when one of them is allowed. The token is rotated from the UI and never shown in a log, an event or a URL. **What it can still see** (Victor, 2026-12-19: accept both, no guard): the topic labels of every repository on that git server, and the user names readable through the release copy (who may write to it, and whether a name exists); the Releases card and INSTALL_GIT_SERVER.md say so. The user search and the admin user list stay refused. The token is limited to the one repository (Forgejo 16 and newer, which the account needs anyway). Anything else a real server shows: the router hands out nothing. No owner steps. Readers: the Foundry Client since v0.181.361 (the credential an optional field); the account itself in v0.181.362, the installers in v0.181.363 |
| D70 | An approval step before the release job signs (2026-12-20, asked about R2b, built on its own branch; it waits for the signing secret and becomes v0.181.365) | **None** (Victor chose it himself): no GitHub environment and no required reviewer. Signing stays as R2b builds it: from R2b's release on, the release job signs `SHA256SUMS` and `ASSETS.SHA256SUMS` with the secret on every tag push, and fails when it cannot (until then both Sign steps go on when they fail). Whoever can push a tag to the repository can therefore have a release signed. |
| D71 | When a sprint's picture review ends (raised by the review of v0.181.366, 2026-12-21, improvement item 4) | **After two rounds** (Victor, 2026-12-21). The must-fix list is set in round 1. What is left after round 2 goes to him in the Inbox as pictures with yes / no, and the sprint's other work carries on meanwhile. |
| D72 | A limit that watches progress (the same review, improvement item 5) | **A sprint stops when it makes no progress, or at 60 agent sessions**, and then asks him (Victor, 2026-12-21). The 60 is a setting of the project. |
| D73 | A user's own slots (the plan audit against v0.181.366, 2026-12-21) | **His own limited key** (Victor, 2026-12-21). Each user's workstation gets its own key, given only to slot hosts assigned to that user and limited there by a forced command to Foundry's slot commands (no shell, no forwarding, no docker). It is removed from the host when the slot moves away, the workstation is revoked or the user is switched off, and the move waits until the host confirms the removal. The admin's shared key never goes to a user's machine. A user may enrol a slot host of their own, which is theirs from the start. Changes D44 for users' machines only. **Built in v0.181.375, off**: a switch on Access → Machines (docs/INSTALL_SLOTS.md, "A user's own key"). A gate and the Studio tools run inside the slot's container, so the key does start commands there. **"Yes, his slot only"** (Victor, 2026-12-21): a user's key may run any script inside the container of a slot assigned to that user, as the container's normal user, and nothing outside it. Tests hold: the container's name and user come from a file only the host's root writes, the script is passed on as data, the container has no way to its host, a push reaches only the slot's two mirrors, each use is logged with the workstation's name, and taking the key out ends its connections and what it started before the host reports it. Agent lanes and Windows slots stay refused. |
| D74 | Whether the player walk's agent sessions are deleted after a walk (2026-12-21) | **"Yes, once archived"** (Victor). As built there is nothing to delete: the walk is a loop of model calls in the coordinator, not an agent session, so no transcript is on the machine. The router's archive keeps the walk's calls with the walk's mark, and gives them to no search, prompt, training set, page or key. |

### 17.2 Decided after 17.1

| # | Question | State |
|---|---|---|
| D62 | A fresh profile for each owner on a Windows slot (raised by the v0.181.348 review, 2026-12-17). The D61 reset leaves both other accounts' profiles: the lanes account's (its `.gitconfig`, Rokit's tools, Kilo and OpenCode settings, PowerShell profiles, Run keys, its own scheduled tasks), where the old owner's gate tools ran and could leave something that runs in the new owner's gates with read access to `C:\Foundry\secrets` and the relay token; and the Studio account's (its registry, Studio plugins, logs, Startup items). On a Linux slot the sign-out deletes the whole home volume. The design: on a change of user both profiles are made again (the installer's per-account setup runs again: Rokit and Studio installed again, the client settings written again). | **Decided** (Victor, 2026-12-17: "Build D62 after W4"): on a change of user both Windows accounts (Studio and lanes) get a fresh profile: the installer's per-account setup runs again, Rokit and Studio are installed again, the client settings are written again. Its own release, after W4 and the two small fixes (the relay pid race, the client settings save). Until it is in place v0.181.348 keeps refusing a Windows slot's move to another user, naming the lanes profile (`slot_pool.WINDOWS_USER_MOVES` is off); D61's reset is built and tested behind it, and D62's release turns the move on. **Built in two releases** (the parent, 2026-12-17): v0.181.353, the fresh profiles (both accounts and their SIDs kept; profiles, their tasks and what they own in Public, ProgramData and Windows\Temp removed; C:\Foundry's shared folders emptied; profiles made again; `account-setup.ps1` writes both accounts' settings again from the installer's record; Rokit pinned in C:\Foundry\tools with its home outside the profile; safe.directory kept per account, in the lanes account's own .gitconfig, written again); v0.181.354, the rest of the audit's D62 items and .352's Known items, and the move turned on. **v0.181.354 built**: `WINDOWS_USER_MOVES` on, behind the move gate (new project's coordinators declare `profile_reset` and reach the router over https, loopback or allow_http; the slot's scripts read at v0.181.354 in the last 3 hours); a new slot key at each move, handed to the slot on the reset's standard input; a move-path finecomb pass ran on its final tree (MOVE_PATH_354.md in the notes folder) and its Medium and most Lows were fixed before the gate. The do-not-enrol line stays until Victor lifts it. |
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
| `tools/migrate_au_watcher.py` | au (one-off) | deleted (v0.181.371) |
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
`C:\Roblox\AssetLibrary`, `C:\Users\owner\.rokit\bin`, the `AU_` env prefix, LAN IPs in `kilo.jsonc`,
Rojo port 34872, "Victor" in tool flags.
