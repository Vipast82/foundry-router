# Roblox game factory: one Foundry, many Roblox games

**Status:** PLAN ONLY, 2026-12-13. Nothing is built. The decisions in section 13 come back to Victor first.
**Base:** Foundry-Router v0.181.303. AnimalUprising (AU) at `C:/Roblox/AnimalUprising` was read, not changed.
**First new game:** Crashmageddon (Roblox, Studio slots, OpenCode, the same stack).

---

## 0. In short

- Victor wants everything built for AU to become the default for every Roblox game. He also wants
  several Roblox games run from one Foundry at the same time.
- The good news: Foundry already runs several projects. The coordinator takes turns between projects,
  keeps every record per project, and refuses cross-project mix-ups. The router keeps one settings
  document per project. The installer enrols a workstation per project. Each project has one active
  workstation. The control center already has a project picker, and its Inbox already covers every
  project.
- What is AU-specific is smaller than it looks. Outside `foundry_coordinator/projects/animaluprising/`
  most AU mentions are examples, defaults or names. The AU adapter itself is mostly "Roblox plus the
  AU repo's working conventions" (plan files, gate.ps1, GateRunner, Lune, done_check). Only a few
  constants are AU game content (device names `AU_*`, suite `S46` run last, the `UI-v3` evidence
  folder, the AU lock folder).
- So the plan has three layers:
  1. **Foundry core** (game-agnostic): router, coordinator engine, client, slots machinery, lanes,
     Lead, control center, training, Distributed Foundry.
  2. **Roblox kit** (shared by every Roblox game): a `roblox` project adapter and Studio gate inside
     Foundry, the `[roblox]` settings table, Roblox skills, the slot image, and a **starter game
     template** (toolchain pins, gate, test runners, hooks, guard tools, rules skeleton, Kilo/OpenCode
     config).
  3. **AU content**: game design, sprints, gameplay code, assets, suite rows, AU rules and AU skills.
- **Crashmageddon can start soon without waiting for AU's full move.** Day one needs: a starter
  template cut from AU's tooling (read only), a `roblox` adapter alias over the AU adapter with four
  constants turned into settings, a fixed Claude split between the two games, the second workstation
  installed with the existing installer, and the slots moved to Crashmageddon. Everything else
  (wizard, router-wide Claude ledger, all-games view, kit upgrades, AU adoption) comes later.
- AU's live sprints stay safe: no AU behaviour change, old module paths and the `[animaluprising]`
  table keep working, golden tests prove AU's prompts and checks do not change, deploys only in a
  sprint gap after the Lead check, and nothing is written to the AU repo except by later AU sprints
  Victor approves.

---

## 1. What Victor asked for (2026-12-13)

1. Not AU-specific. All AU work (automation, development flow, gates, rules, Lead and watch duties,
   asset pipeline) becomes the default for every Roblox game.
2. Several Roblox projects managed at the same time from one Foundry.
3. Now: AU is in owner game testing plus code fixes on THIS workstation, where Victor also works as the
   Roblox developer. At the same time Crashmageddon starts coding.
4. He will probably set up a SECOND workstation to run Crashmageddon's coding and give it the slots.
   This workstation keeps AU testing and fixes.

---

## 2. What exists today (checked in the code)

| Fact | Where |
|---|---|
| The coordinator loads every `<id>/project.toml` in its profiles folder; projects take turns (round robin); every row carries its project id; cross-project dependencies and two profiles on one workspace are refused | `profile.py:449`, `cli.py:619`, `docs/COORDINATOR.md:248-256` |
| An adapter is picked by import path: `[adapter] module = "pkg.mod:Class"`; none = `GenericAdapter` (tasks from a TOML/JSON file, `[[verify.checks]]`) | `profile.py:390`, `adapters/__init__.py:30` |
| The router keeps one versioned settings document per project; a project appears once it has a draft or revision | `foundry_router/automation_store.py:404` |
| The installer enrols a workstation per project; a code for another project ADDS that project; `[workspace.projects]` holds several games on one client | `install/workstation.ps1:17-21`, `foundry_client/config.py:62-74` |
| One active workstation per project, others on standby (Make active on Machines) | `foundry_router/machines.py:282`, `docs/INSTALL_WORKSTATION.md:305` |
| A slot is written into ONE project's settings (`slots.<id>`); the slot lock `slot:<id>` lives in that coordinator's store | `machines.py:4`, `slots.py` |
| The slot game mirror name: `AnimalUprising` for AU or no project, else the project id | `machines.py:134`, `slots.py:100`, `install/slot.ps1` |
| Control center: one project at a time (`S.project`), Inbox across every project | `ui/static/control.html:2703, 3239` |
| The Claude cap (`[resources] claude_agents`, `_over`, `claude_usage_pct`) is per coordinator; the usage figure comes from the router | `foundry_coordinator/budget_mode.py`, `tracks/resources.py`; memory note *claude-agent-cap* |
| The local GPU stream count (`resources.local_streams`) and the Blender pool are also per coordinator | memory note *strata-parallel-local-streams* |
| The AU adapter reads `opencode.jsonc` for an OpenCode project | `projects/animaluprising/adapter.py:2823` |
| The Studio lock file defaults to `C:/Roblox/_scratch/studio.lock` for every project (`AU_LOCK_DIR`) | `adapter.py:1112` |
| The settings UI is built from `foundry_automation/schema.py`; `[animaluprising]` is a table with 14 keys | `schema.py:893`, `automation.html:646` |
| `[fast_lane] gate_module` and `[studio_calls] runner_module` default to `...projects.animaluprising.studio_gate` | `schema.py:162, 199` |

What does NOT exist yet: a starter game template, a game-neutral Roblox adapter, a "new game" step,
a Claude or GPU budget shared across two coordinators, an all-games control center view, and a way
to move a slot from one project to another in the UI.

---

## 3. The three layers

### 3.1 Foundry core (game-agnostic)

Router, personas, routes, backends, secrets, training store. Coordinator engine, queue, lanes,
tracks, Lead and watch duties, auto-heal, budgets, decisions, publish. Foundry Client, installers,
self-update, Fleet. Slot machinery (container, ssh, checkout, lease). Distributed Foundry lanes.
Control center and admin UI. `GenericAdapter`.

Core fixes this plan needs (AU names inside core code):
- `memory/manager.py:35` commits with `AU_ALLOW_SCOPE`: take it from `adapter.commit_env`.
- `helpers.py:357,374` default agents `au-helper`, `au-planner`, `au-review`, ...: take them from the
  project's agent prefix (default plain names; AU keeps `au-`).
- `builder.py`, `kilo_config.py:168`, `services.py:589`, `skills_preload.py:66`: `au-builder`,
  `au-blender-asset`, AU prompt text and `C:/Roblox/_secrets`: move into `[builder]` settings with AU
  values in AU's profile.
- `adapters/project.py:463` `studio_sync_for()`: a generic hook the kit adapter fills.
- `profiles.py:45` preset `animaluprising-kilo`: rename `kilo-default`, keep the old id as an alias.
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
| `foundry_client/doctor.py`, `resources.py`, `lane.py` | already outside | match any Roblox project, `studio_gate` generically, `<PREFIX>_LUNE_*` |
| `foundry_training/adapters/gate.py` | already outside | verdict path from settings |
| `contrib/skills/roblox-*` (27 skills) | already generic | plus generic versions of `au-fast-lane`, `au-runtime-gate`, `au-sprint-resume`, `au-blender-asset` |
| `contrib/studio-slot/*`, `install/slot.ps1`, `install/junction/` | already outside | `AU_*` env becomes `GAME_*`; `SLOT_GAME` required; AU's never-publish place id from router settings only |
| `[roblox]` settings table | `[animaluprising]` | see 3.4 |
| `projects/roblox/project.example.toml` | AU's profile minus AU values | what the installer copies for a new Roblox game |
| **Starter game template** `kits/roblox/template/` | cut from AU's tooling (section 4) | copied into a new game repo |

### 3.3 AU-only content

The AU repo's game: `src/` gameplay (most of 669 files), `assets/` (about 8,500 files), design, content,
localization, `MASTER_ORDER.md`, `SPRINTS*.md`, `docs/progress`, `docs/evidence`, `docs/memory`, the
439 Lune specs and 370 Studio checks, the rows of `tests/RegressionIndex.lua` (1.2 MB), the AU data in
`GateRunner.lua` (`EXPECTED_BOOT`, `MOUNTED_TESTS`), about 140 Blender builders and 85 palettes, face
texture scripts, `release/require_allow.json`, the AU universe and place ids, the 731 asset ids.

On the Foundry side: `projects/animaluprising/` shrinks to `class AnimalUprisingAdapter(RobloxGameAdapter)`
with AU's values (AU device names, `S46` last, `UI-v3` folder, `require_rule_amendment`, the
`review_evidence_item_chars` / `review_suite_lines` keys), `RULE_AMENDMENT.md`, `au-*` skills that
stay AU (`au-ui-v3`, `au-roblox-world-building`, AU parts of `au-blender-asset`), the AU
`project.example.toml` and `queue.example.md`, `contrib/coordinator-pilot/` (an AU pilot),
`tools/migrate_au_watcher.py` (one-off; delete), `docs/STUDIO_GATE.md` AU parts,
`docs/UI_SPRINT_MODEL_POLICY.md`, `docs/plans/AU_UI_REWORK_PLAN.md`, `reports/ASSET_PIPELINE_REVIEW_2026-11.md`.

Every AU-mentioning file is placed in Appendix A (Foundry) and Appendix B (AU repo).

### 3.4 Settings: `[roblox]` and the game file

`[roblox]` (new schema table, one per project, UI control + config POST allow-list for every key):

| Key | Today | Default for a new game |
|---|---|---|
| `studio_sync`, `infra_checks`, `lune`, `lune_reuse`, `lune_timeout_s`, `lune_workers`, `stylua`, `python`, `live_test_sources`, `intermediate_outputs`, `runtime_fingerprint` | `[animaluprising]` | same defaults |
| `env_prefix` | `AU` hardcoded | `GAME` (AU sets `AU`) |
| `devices` | `AU_1920x1080`, ... in `studio_gate.py:90` | `GAME_1920x1080`, ... same sizes |
| `run_last_suites` | `{"S46"}` | `[]` |
| `evidence_folder` | `docs/evidence/UI-v3/{task}` | `docs/evidence/{task}` |
| `lock_dir` | `AU_LOCK_DIR` or `C:/Roblox/_scratch` | `<scratch>/<project id>` |
| `secrets_dir_deny` | `C:/Roblox/_secrets/*` | `<scratch root>/_secrets/*` |
| `agent_prefix` | `au-` everywhere | `""` |
| `rojo_port` | 34872 in the game files | 34872 (another value if two games share a machine) |
| `test_universe_id`, `test_place_id`, `live_universe_id`, `never_publish_place_ids` | AU files and slot settings | from the new-game step |

AU keeps `[animaluprising]`: the loader reads it as `[roblox]` for AU (schema alias, shown once in the UI
as "Roblox game"). Only `require_rule_amendment`, `review_evidence_item_chars` and `review_suite_lines`
stay in an AU table, because they are about AGENT_RULES.md.

In the game repo, a small `game.toml` (template file) holds the game's identity for its own tools:
name, `env_prefix`, universe and place ids, Rojo port, kit version. Tools read it instead of
hardcoding AU's ids. Secrets stay out of it (Open Cloud key = a secret-store name).

---

## 4. The starter game template (`kits/roblox/template/`)

Cut from AU by reading only. Every file below is copied, stripped of AU names and ids, and given a
neutral sample so the gate is green on day one (one sample service, one Lune spec, one Studio check,
one regression row).

| Area | Files | Change from AU |
|---|---|---|
| Toolchain | `rokit.toml` (rojo 7.7.1, wally 0.3.2, selene 0.33.0, stylua 2.6.0, lune 0.11.2), `selene.toml`, `stylua.toml`, `.gitattributes`, `.vscode/settings.json` | pins kept; Foundry's `install/pins.env` test checks they agree |
| Packages | `wally.toml` (empty dependency list; React and ProfileService offered as options) | neutral package name |
| Rojo | `default.project.json`, `release.project.json` | tree kept (Shared, TestLib, Assets, Packages, Server, Client, First, Checks); per-test mounts and AU asset folders removed; name from `game.toml` |
| Identity | `game.toml` | new |
| Gate | `tools/gate.ps1`, `tools/hash_fnv.ps1/.py`, `tests/GateRunner.lua`, empty `tests/RegressionIndex.lua` | `EXPECTED_BOOT` and `MOUNTED_TESTS` move to a data file; "Cline" and AU section numbers dropped |
| Tests | `tests/lune/run.luau`, `lib/T.luau`, `lib/Loader.luau`, `lib/ServiceHarness.luau`, `tests/lib/{StoryHarness,VisHarness,VisDiff,UiLayoutCheck}.lua`, `tests/checks/`, `docs/playbooks/templates/check_template.lua` | `AU_` env prefix from `game.toml` |
| Guard | `tools/hooks/{pre-commit,commit-msg,precommit_check.py}`, `tools/guard/{run,outline,eol,checkpoint,done_check,plan_new,guardlib}.py`, `tools/coord/lock.py` | `AU_ALLOW_*` becomes `<PREFIX>_ALLOW_*`; lock dir per project; `apply_rules.py` not copied |
| Capture | `tools/capture-window.ps1`, `capwin-lib.ps1`, `capwin_smoke.ps1`, `capture_studio.ps1`, `ScrollSweep.lua`, `capwin.config.json` (sample) | display settings per machine |
| Release | `tools/release/BuildCheck.luau`, `check_build.luau`, empty `require_allow.json` | none |
| Cloud | `tools/assets/roblox_cloud.py` | ids from `game.toml`; key from the secret store; `--yes-victor-approved` becomes `--yes-owner-approved` |
| Runtime code | `src/server/ServiceLoader.lua`, `Runtime.server.lua`, `src/client/ControllerLoader.lua`, `Runtime.client.lua`, `src/shared/Net/Net.lua`, core `src/shared/Util/*` (Signal, Trove, Timer, TableUtil, Rng, Environment, SettingsStore) | an empty `Remotes.lua`; `Config/Environment.lua` reads ids from config |
| Rules | `AGENT_RULES.md` core (sections 1-14, 16, 18, 20, 21, 24, 27, 30, 32, 34 and the Blender and visual sections), with the coordinator amendment (§1a) already applied; `docs/rules/SESSION_CORE.md`; `docs/rules/FAST_LANE_RULES.md`; `docs/rules/GAME_RULES.md` (empty, the game's own) | paths, ids and "Victor" become settings or "the owner" |
| Docs | `docs/ARCHITECTURE.md` skeleton, `PIPELINE_RUNBOOK.md`, `COORDINATOR_GUIDE.md`, `VISUAL_FEEDBACK_RULE.md`, playbooks PB1/PB2/PB5/PB9 and templates, runbooks (test experience, update, rollback, restore, live switches) | AU history removed |
| Folders | `docs/progress/` with `STATE.md` and `_SUMMARY_TEMPLATE.md`, `docs/memory/`, `docs/evidence/`, `MASTER_ORDER.md` (empty table), `.gitignore` (generic lines only) | |
| Agent config | `kilo.jsonc` and `opencode.jsonc` are NOT committed (AU's are untracked, Foundry writes them). The kit keeps a template Foundry renders: provider = this router, personas, the two Studio MCP servers at the pinned version, the Studio script-write denies, skill allow-list, agents named from `agent_prefix`. `.kilo/rules/` and `.opencode/` rule pointers are committed | |
| Optional asset pack | `tools/blender/{_bl,envkit,rig_common,rig_quadruped,r15_fit,retarget_r15,export_fbx,export_clip_json,mesh_report,render_views,ref_setup,ref_iou,palette_remap,pack_images,calibrate_export}.py`, `fbx_settings*.json`, `r15/`; 2D/audio tools; asset ledger tools with neutral wording | off unless the game turns on the asset pipeline |

**Kit version.** The template writes `.foundry/kit.lock`: kit version plus a hash of every kit file. A
later `kit upgrade` (phase 3) offers a prep-queue change for kit files the game never edited, and
a sprint for the ones it did.

---

## 5. The generic `roblox` adapter

1. Move the code of `projects/animaluprising/{adapter,studio_gate,lune_cache,kilo_checkpoint,closeout_template,review_sheet,reference_render}.py`
   into `projects/roblox/`. Class `RobloxGameAdapter`.
2. Read every AU constant from `[roblox]` (3.4) with AU's value as the AU default.
3. `projects/animaluprising/adapter.py` becomes a subclass with AU's values. The old module paths
   stay importable (shim modules), because live profiles, slot commands and `pkill` patterns use them:
   `projects.animaluprising.adapter:AnimalUprisingAdapter`, `projects.animaluprising.studio_gate`.
4. `schema.py` defaults for `gate_module` and `runner_module` move to `projects.roblox.studio_gate`.
   AU's deployed settings keep their explicit value until AU moves.
5. `resources.py:78` matches `studio_gate` in any package. `slots.py:816` kills both names.
6. `game_repo_name()` stays `AnimalUprising` for AU (slots already have that mirror); every other
   project uses its id. `au_push_url` gains the name `game_push_url`; the old key is still read.

**Day one (phase 0) does only a small part:** a `projects/roblox/` package whose `RobloxGameAdapter`
IS the AU class with four constants read from settings (devices, run-last suites, evidence folder,
lock dir) and the AU values as defaults. No code moves. AU's behaviour cannot change because every
default is today's value.

---

## 6. Per-project settings in the UI

- Automation → Settings already has a project picker and builds forms from the schema
  (memory note *project-settings-ui-is-schema-driven*). The new `[roblox]` table shows up there.
  Every key gets a UI control and a config POST allow-list entry (memory notes
  *everything-configurable-in-ui*, *config-post-allowlist*).
- A short **Game** card on top of each Roblox project: name, kit version, TEST/LIVE ids, Rojo port,
  studio sync mode, owning workstation, slots, Claude share, asset pipeline on/off.
- The control center gets a game chip on every session and queue row, and a per-game color.

---

## 7. Creating a new game

### 7.1 By hand (day one, for Crashmageddon)

1. Victor: create an empty GitHub repo `Vipast82/Crashmageddon`, a TEST and a LIVE experience, and
   give the slots' Roblox account edit access to the TEST place. (Owner step.)
2. Victor: put the repo deploy key and the Open Cloud key in Access → Secrets under project
   `crashmageddon`. (Owner step.)
3. Seed the repo: a Foundry command copies `kits/roblox/template/`, fills `game.toml`, commits
   `kit: initial v<kit>` and pushes once (with Victor's OK in the step).
4. Create the project on the router: a first settings draft from `projects/roblox/project.example.toml`
   (client = OpenCode, personas, `[roblox]` values, `[publish] mode = "push"`), deploy it.
5. Add the second workstation on Access → Machines for `crashmageddon`, run the installer (section 9).
6. Victor writes the first approved queue (or the Sprint Manager does), the coordinator starts.

### 7.2 The wizard (phase 3)

Setup → Projects → **New Roblox game**: id, display name, repo URL (empty or existing), coding client
(Kilo or OpenCode), personas, TEST/LIVE ids, secret names, slots to assign, owning workstation. It
does 7.1 steps 3-5 and shows the enrollment code and install command. The same as a CLI
(`python -m foundry_coordinator new-game ...`) for a Linux workstation. Seeding never overwrites a
repo that already has commits.

---

## 8. Two games at once: AU here, Crashmageddon on a second workstation

### 8.1 Who owns what

| Thing | AU | Crashmageddon |
|---|---|---|
| Router | shared: one router at 192.168.0.112, LAN only, unchanged | same |
| Coordinator | this workstation (active for `animaluprising`) | workstation 2 (active for `crashmageddon`) |
| Coding client | Kilo (as today) on port 4096 | OpenCode on 4120 (the new-setup default since v0.181.303) |
| Studio | Victor's Studio here: owner testing, fixes, main-line gates under `studio-reserve` | workstation 2's own Studio for main-line gates (if Windows); else none |
| Slots | none while Crashmageddon has them (AU fixes run on the main line) | slot-1..3 (and slot-4 when built) |
| Rojo port | 34872 | 34872 (separate machine) |
| Studio lock | `C:/Roblox/_scratch/studio.lock` (unchanged) | its own machine's scratch |
| Claude agents | share A (8.3) | share B |
| Local GPU stream (Strata) | share (8.3) | share |
| Media_Gen, router helpers, training | shared, project-tagged already | same |
| Lead and watch duties | AU's coordinator, AU cases | Crashmageddon's coordinator, its cases |

Each project keeps exactly one active workstation. Either machine can be standby for the other
project later (the installer ADDS a project), but only one runs it.

### 8.2 Slots

- A slot belongs to one project at a time. Two coordinators using one slot would collide: the slot
  lock lives in each coordinator's own store. Sharing a slot is not part of this plan's early phases.
- Moving a slot: wait until AU's slot tracks are finished (no track bound), then rewrite the slot's
  settings into Crashmageddon's document (container, `repo` = `/home/studio/work/Crashmageddon`,
  `game_push_url`, TEST place id, never-publish ids), seed the game mirror on the slot host, re-seed
  Rojo, open the Crashmageddon TEST place in the slot's Studio. Day one: by hand with the existing
  slot CLI and settings. Phase 2: a **Move slot to project** button on Access → Machines.
- Workstation 2 needs ssh access to the slot hosts (its own key, added by the installer's slot step).
- Slots keep their limits: no frame timing work, no 2-player tests where memory is short (memory
  note *slots-no-timing-work*). Crashmageddon's timing and feel checks need a Windows Studio.

### 8.3 Claude cap, GPU and the other shared limits

Today each coordinator counts only its own Claude agents. Two coordinators with `claude_agents = 5`
could run 10. The usage figure (75 % rule) is read from the router, so both see it.

- **Day one:** split by settings, no code. AU `claude_agents = 2`, `claude_agents_over = 1`;
  Crashmageddon `claude_agents = 3`, `claude_agents_over = 1`. Total 5 and 2, as Victor set.
  `local_streams`: Strata has one stream; give it to one game (decision D6), the other runs local
  work nowhere.
- **Phase 2:** a router **seat ledger**: the router hands out Claude seats and local GPU streams.
  A coordinator asks before it starts a Claude agent or a local session. Each game has a minimum
  and a maximum; an idle game's seats can be borrowed and are given back at the next start. Lead and
  reviewer calls stay uncounted, as today. The Blender pool and Media_Gen use the same ledger.
- Budgets (`docs/BUDGETS.md`) already match by project; a per-game daily cap is a setting.

### 8.4 Ports and Studio per machine

- Separate machines: all defaults work as they are (Kilo 4096, OpenCode 4120, Rojo 34872, client UI).
- Two games on ONE machine (not planned now, but kept possible): one Kilo or OpenCode server serves
  both folders; each game needs its own Rojo port and lock dir (`[roblox] rojo_port`, `lock_dir`).
  One Studio per machine: the gate talks to one Studio. Two Studio processes need instance targeting
  in the gate (the MCP servers support it); that is a later item, not in this plan's phases.

### 8.5 The control center with two games

Each coordinator already reports to the router under its project id, and orders are per project.
Changes (phase 2):
- An **All games** choice in the project picker. Live shows sessions of both games, each with a game
  chip. Queue shows one lane set per game, side by side. Inbox already covers every project.
- The header status sentence names each game ("AU: 1 sprint, owner testing; Crashmageddon: 3 running").
- Every action keeps going through the right project's endpoints; a drag never moves work between games.
- Phone: the game chip in each row; the picker in More.

### 8.6 The second workstation install

The existing Windows installer covers almost all of it:
1. Access → Machines → Add workstation, project `crashmageddon`, OS Windows. Enrollment code.
2. On workstation 2 run `workstation.ps1 -Router http://192.168.0.112:11435` with that code.
3. Components: OpenCode (not Kilo), Studio MCP and plugin, rokit and the game's tools, Rojo (or
   `studio_sync = mcp_push`), Blender only if the asset pipeline is on, Media_Gen client.
4. The installer clones the game, writes `client.toml` (`workspace.project = "crashmageddon"`),
   `project.toml` from `projects/roblox/project.example.toml` (needs phase 0: today a project with no
   example profile gets the generic `_template`), and `opencode.jsonc`.
5. Make active on Machines for `crashmageddon`.

Distributed Foundry (remote lanes on slots, built and switched off) is **not needed on day one**.
Slot tracks run the ordinary way (the coordinator drives the slot over ssh). Remote lanes can be
turned on for Crashmageddon later, which also tests them away from AU.

A Linux workstation 2 also works (`install/workstation.sh`), but then Crashmageddon has no main-line
Studio: every Studio check runs on slots, and timing work has nowhere to run (decision D4).

---

## 9. Moving AU onto the kit without breaking its live sprints

Rules for every step:
- No change in what AU's sessions see or what its checks do. **Golden tests:** before the move,
  record the AU adapter's outputs on fixed fixtures (implement, repair and closeout prompts,
  verify rows, required checks, session permissions, readiness rows, `studio_gate calls --dry-run`
  plans, the settings the UI shows). After the move they must be byte-identical.
- Old module paths and `[animaluprising]` keep working until AU's settings are changed on purpose.
- Deploy only in a sprint gap, Lead-case check first, read it, then deploy (memory note
  *deploy-after-lead-check*). Never restart the live stack from a planning or build session.
- AU repo changes only through AU sprints that Victor approves, queued after owner testing ends:
  `AU-KIT-1` (replace AU copies of kit tools that are identical), `AU-KIT-2` (move AU's `AU_*` env
  names to read `game.toml`, keeping `AU` as the prefix), `AU-KIT-3` (adopt the split rules: core
  from the kit, AU sections into `GAME_RULES.md`). Each is optional; AU works without them.
- AU keeps its `au-` agent and skill names through `agent_prefix = "au-"`.

---

## 10. Phases, in release order

### Phase 0: Crashmageddon day one (small, first)

| Item | What | Where |
|---|---|---|
| 0.1 | Starter template v0 (section 4) with a green sample gate; no asset pack yet | Foundry `kits/roblox/template/` |
| 0.2 | `projects/roblox/` alias adapter, four constants read from `[roblox]` (AU values as defaults); `projects/roblox/project.example.toml`; installer picks it for a project created as Roblox | Foundry |
| 0.3 | `[roblox]` schema table with just the keys 0.2 needs (`devices`, `run_last_suites`, `evidence_folder`, `lock_dir`) plus `studio_sync` read from either table; UI + allow-list | Foundry |
| 0.4 | `game_repo_name` and slot scripts accept any game (they already do for a non-AU id; check `slot_blender.py`'s hardcoded `/work/AnimalUprising` clone) | Foundry |
| 0.5 | Seed command for a new repo from the template | Foundry |
| 0.6 | Settings only: Claude split, `local_streams` split | live settings (Victor applies) |
| 0.7 | Owner steps, last: repo, experiences, secrets, workstation 2 install, slot moves, first queue | Victor |

**Can be skipped on day one:** the wizard, the router seat ledger, the all-games view, the Move slot
button, kit upgrades, the full code move into `projects/roblox/`, renaming `[animaluprising]`,
generic skill versions, the asset pack, the rules split in AU, AU adoption sprints, router and docs
wording, test file renames, remote lanes. Crashmageddon's first sprints are code and tests; assets
come later.

### Phase 1: the real kit adapter

Move the code (section 5) with golden tests; the full `[roblox]` table; the core fixes in 3.1;
`game_push_url`; doctor, resources, lane and training read the kit settings; `GAME_*` env names in
the slot image and compose files (`AU_*` still read); the slot image release bumps (Fleet warns until
slots are rebuilt).

### Phase 2: running several games

Router seat ledger (Claude, local GPU, Blender); control center All games view and game chips;
Move slot to project; per-project lock dir and Rojo port; budgets per game.

### Phase 3: new games in one step

The wizard (7.2); `kit.lock` and `kit upgrade`; the Linux CLI path.

### Phase 4: kit content

Generic `roblox-*` versions of `au-fast-lane`, `au-runtime-gate`, `au-sprint-resume`, `au-blender-asset`;
the rules split (core vs game); playbooks and runbooks; the asset pack (Blender kit, 2D/audio tools,
asset ledger); router, bench and doc wording (`protocolbench`, `evalharness` sample, placeholders).

### Phase 5: AU on the kit

`AU-KIT-1..3` sprints (owner-approved, after owner testing); AU's deployed settings move to `[roblox]`
and the kit module paths; the 35 test files that only use `animaluprising` as a fixture name move to
`my-game`; the shims stay one more release, then go.

Each phase is its own release (version bump and notes before the gate, memory note
*bump-before-the-gate-run*).

### Test strategy

- **Golden AU tests** (phase 0 and 1): AU outputs byte-identical before and after.
- **The template is a test project.** A test seeds the template into a temp repo and runs its host
  gate half and Lune runner (when `lune` is present), and the adapter's dry runs against it, like
  `contrib/coordinator-pilot/fixture-game`.
- **Two coordinators, one router** (phase 2): two fake coordinators against the router's seat ledger;
  never more than the total; borrowing and give-back; a coordinator that dies frees its seats.
- **Slot move**: fake slot host; a slot bound to a running track cannot move.
- The 15 tests that pin AU defaults (Appendix A.3, kind c) change in the same commit as the code.
- Gate as today: tests minus coordinator, then the coordinator tests in two halves, one gate at a
  time, own short `--basetemp`, full output kept (memory notes *gate-split-40-min-cap*,
  *parallel-pytest-basetemp*, *keep-full-test-output*). Passed work is not re-run
  (*never-rerun-passed-work*).
- No test touches the live coordinator, router, slots or AU repo. The live test is Crashmageddon's
  first sprint, an owner step.

---

## 11. Order of work for the build sessions

1. Phase 0 items 0.1-0.5 (one release). 0.1 and 0.2-0.4 can be built in parallel (different files).
2. Victor's owner steps for Crashmageddon (0.6, 0.7).
3. Phase 1 (can start while Crashmageddon runs on phase 0).
4. Phase 2, then 3, then 4. Phase 5 after AU's owner testing ends.

---

## 12. Risks

| Risk | Guard |
|---|---|
| The phase-0 alias carries hidden AU assumptions into Crashmageddon (suite ids, boot counts, AU paths in prompts) | the template ships its own GateRunner data; a template test runs the adapter against it; Crashmageddon's first sprint is a small pilot |
| Refactoring a 3,600-line adapter and a 6,300-line gate breaks AU mid-testing | phase 0 moves no code; phase 1 behind golden tests; deploy only in a sprint gap after the Lead check |
| Two coordinators overspend Claude | day-one split by settings; phase-2 ledger |
| A slot moved while an AU track uses it | move only with no bound track; the Move button refuses otherwise |
| The slots' Roblox account cannot open Crashmageddon's TEST place | owner step lists it; the slot doctor checks the place opens |
| A Crashmageddon session publishes to the wrong experience | never-publish ids and TEST-only ids per project; `roblox_cloud.py` reads `game.toml`; publish denies stay |
| Kit and game drift apart | `kit.lock` and `kit upgrade` (phase 3) |
| AU names hide in core code (helpers, memory commits, builder) | fixed in phase 1 (3.1); a test greps core packages for `au-` and `AU_` outside the AU package |
| Secrets mixed between games | secret-store groups are per project already; slot keys per slot |
| One router is a single point for both games | as today; nothing new |

---

## 13. Decisions for Victor

| # | Question | Recommendation |
|---|---|---|
| D1 | Where does the starter template live: inside Foundry (`kits/roblox/template/`, versioned with the adapter) or a separate GitHub template repo? | Inside Foundry |
| D2 | Day one: run Crashmageddon on the AU adapter through the `roblox` alias, or wait for the full kit adapter? | The alias (phase 0) |
| D3 | Slots: give all of them to Crashmageddon once AU's slot tracks finish, or keep one for AU fixes? | All to Crashmageddon; AU fixes on the main line |
| D4 | Workstation 2: Windows (own Studio for main-line gates and timing checks) or Linux (slots only)? | Windows |
| D5 | Claude split until the router ledger exists: AU 2 / Crashmageddon 3, and 1 / 1 over 75 %? | Yes |
| D6 | Strata's one local stream: Crashmageddon or AU? | Crashmageddon (bulk coding); AU fixes on frontier personas |
| D7 | Crashmageddon's experiences: under your personal account or a group? Does the slots' Roblox account get edit access? | Your call; the slot account needs edit access to the TEST place |
| D8 | Crashmageddon's rules: the kit core rules with the coordinator amendment applied from day one, or a full copy of AU's rules? | Kit core rules |
| D9 | Crashmageddon's coding client: OpenCode only (Foundry-Kilo-* personas through the `opencode` key), or Kilo too? | OpenCode only |
| D10 | Asset pipeline (Blender, Media_Gen, asset judge) for Crashmageddon: on from the start, or after the first code sprints? | After the first code sprints |
| D11 | Who writes Crashmageddon's first sprint queue: you, or the Sprint Manager from your design notes? | Sprint Manager drafts, you approve |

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
| (b) test the AU adapter, gate or AU modules: `tests/coordinator/` test_animaluprising, test_au_build_checkpoint, test_au_evidence_contract, test_au_guard_runner, test_au_review_evidence, test_audit_d_decisions_commits, test_builder_per_model, test_evidence_ledger, test_fast_lane, test_lane_phase_c, test_live_tests, test_lune_speed, test_mcp_stdio, test_opencode_followups_v256, test_orphan_studio_lock, test_pins, test_planner_handoff, test_ref_views, test_reference_render, test_revamp_gate, test_revamp_scope, test_revamp_subagents, test_review_sheet, test_rules_streamline, test_scope_v01451, test_skills_install, test_studio_calls, test_studio_gate, test_studio_gate_calls, test_studio_sync_v299, test_studio_tracks_v0145, test_throughput_e, test_tracks_analysis, test_ui02_partial_build, test_w1_nohuman; `tests/` test_agent_servers_v298, test_port_and_deny_v303, test_prod_review_v294 | 38 | keep importing the old paths (shims) in phase 1; they become the golden net; move to kit paths in phase 5 |
| (c) pin an AU default or load AU's real profile: test_lead_manager, test_workstation_client, test_training_data_safety_v297, training/test_acceptance (AU profile); test_slots, test_slotkeep, test_lane_b3, test_lane_windows, test_machines, test_machines_install, test_slot_installers (mirror default); test_persona_profiles, test_operations, test_settings_gui_parity_automation, test_eval_honesty_real_answers (preset, key, eval text) | 15 | change in the same commit as the code they pin |
| (a) `animaluprising` only as a fixture name or path: `tests/client/` test_client_w5, test_resources, test_setup_wizard, test_studio_reopen, test_workstation_install; `tests/coordinator/` fixtures/fake_mcp_server, test_build_journal, test_crashguard, test_infra_wait, test_selfheal_rerun, test_lane_review_followups, test_lead_full_authority, test_situation, test_slot_fetch, test_visual_full_list, test_visual_model_approval; `tests/` test_automation_store, test_automation_ui, test_automation_view, test_blender_pool, test_budget_caps, test_code_checks, test_lane_keys, test_media_adapter, test_orchestration, test_protocol_v220, test_role_rules, test_role_rules_w2, test_secret_store, test_slot_blender, test_slot_secrets, test_slot_ssh, test_training_switches, test_workstations; `tests/training/` test_integration | 35 | leave; bulk rename to `my-game` in phase 5 |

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
