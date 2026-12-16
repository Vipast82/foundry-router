# {{GAME_NAME}} — Asset Pipeline Runbook

This page lists the asset tools, how to call them, and the loops that use them.
Read it before an asset task instead of rediscovering the tools.
§1–§6 cover 2D and audio. §7 is the 3D runbook. §8 covers the asset library.

Rules that always hold:
- Do not rewrite a tool to make it pass. A tool bug: write down the failing input, send a `MEMORY_NOTE` for `KNOWN_ISSUES.md` (the coordinator writes it to `docs/memory/KNOWN_ISSUES.md`), and stop that item.
- Every tool prints a verdict line (`... PASS` / `... FAIL`). Exit code 0 = pass.
- Scratch output goes under `tmp/` (git-ignored). Never edit a committed asset to test a tool. Copy it first.
- Sizes, budgets and loudness live in `docs/ENVIRONMENT.md`. This page repeats them only for convenience.

## 0. The asset bible and the ledger

Two files drive every asset task:
- `docs/design/ASSET_BIBLE.md` says *what* to make. The tools read these parts:
  - §1 style lock (palette, shapes, outline rules).
  - §2 prompt templates (T-ICON, T-BADGE, SFX lines with `[SOUND]` and so on).
  - §2.5 target sizes (the studs each 3D asset must measure, with a written source).
  - §2.6 approved concept index (one row per asset id: image, review notes, approval). No §2.6 row = not approved.
  - §4 per-asset briefs (one entry per id, with its must-pass list).
- `docs/design/ASSET_LEDGER.md` says *where* each asset stands. One table row per id:
  `| ID | category | batch | status | task | asset id | note |`.
  Statuses move forward only: `not-started → concept → concept-approved → model → uploaded → in-engine-verified`
  (plus `deferred-post-launch`). `tools/assets/ledger.py` is the only thing that edits it.

Asset ids look like `PREFIX-NAME`: `ICO-` icons, `UI-` UI art, `BDG-` badges, `PAGE-` game page art,
`SFX-` / `MUS-` / `VO-` audio, `VFX-` particle textures, `CH-` characters, `EN-` enemies or units,
`NPC-`, `PRP-` props, `ENV-` environment kits, `GEAR-`, `COS-` cosmetics, `TWR-` placeables.
A game may add prefixes; keep `checklist_from_bible.py` (`FOLDER`, `KIND`) and `gen_assetids.py` (`BIBLE_ID_RE`) in step.

## 1. The 2D and audio tools (`tools/assets/`)

All tools take `--help`. All except `roblox_cloud.py` take `--selftest` (offline, self-contained).
`roblox_cloud.py` uses subcommands: `roblox_cloud.py selftest`.

| Tool | Command shape | What it does | Verdict line |
|---|---|---|---|
| `selftest_all.py` | `[--ffmpeg <exe>] [--blender <exe>]` | Runs every tool's selftest (Blender tools only with `--blender`; every `tools/blender/build_*.py` too). | `SELFTEST_ALL PASS: N/N tools` |
| `checklist_from_bible.py` | `<IDs...> [--sprint T] [--force] [--stdout]` | Writes `assets/source/<cat>/<ID>/checklist.md` from the bible and ledger. Exits 2 for a 3D id with no §2.6 row. | `CHECKLIST <ID> -> ... OK` |
| `alpha_check.py` | `[--circle] [--min-size N] [--out-dir D] <pngs>` | Size, alpha present, white halo ≤ 3 % of edge pixels, (badges) nothing outside the crop circle. Writes `<name>.check.png` (dark and light tiles). | `ALPHA_CHECK <file> PASS` |
| `whitebg_cut.py` | `<master.png> --out F --size N\|WxH [--keep-holes]` or `--batch spec.json` | Cuts a flat white background to alpha and exports at the import size with a 6 % margin. | `CUT <out> PASS` |
| `mask_alpha.py` | see `--help` | Turns a white-on-black particle mask into a white texture with alpha. | `MASK <file> PASS` |
| `sprite_pack.py` | `--cell N --out F [--sheet NAME] [--pad N] [--sort] <pngs>` | Packs equal-size icons into a 1024² sheet + `.rects.json` + `.rects.lua`. Refuses duplicates, overflow and blurry upscales. | `SPRITE_PACK <out> PASS` |
| `contact_sheet.py` | `OUT <imgs> [--tile N] [--cols N] [--bg dark\|light\|checker] [--title T] [--html H] [--refs ...]` | Grid PNG for a vision pass, plus an HTML review page for the owner (Approve / Redo / Copy decisions). | `CONTACT_SHEET OUT PASS` |
| `palette_sample.py` | `--regions R.json [--sheet PNG] [--md -] [--k 4]` | Samples the main colours of concept regions for palette swatches. Never edits the palette. | `PALETTE_SAMPLE ... PASS` |
| `ref_align.py` | `<ID> [--sheet PNG] [--targets JSON] [--out DIR] [--check-only]` | Turns an approved 3-view concept sheet into a calibrated reference pack (§7.3). | `REF_ALIGN PASS` / exit 2 |
| `audio_post.py` | `IN OUT --kind sfx\|voice\|music [--dur A-B] [--wave PNG] [--loop] [--ffmpeg <exe>]` | Trims, levels and encodes one sound, then re-measures it. Writes `OUT.json`. | `AUDIO_POST OUT PASS` |
| `listening_sheet.py` | `OUT <oggs> [--title T] [--bible FILE] [--roblox candidates.csv]` | HTML page where the owner picks sounds. Library candidates must be Roblox-authored. | `LISTENING_SHEET OUT PASS` |
| `ledger.py` | `get <ID>` / `set <ID> <status> [--assetid N] [--sprint T] [--note T]` / `list` / `check` | Reads and edits one ledger row. `check` validates the whole file (run it before each commit). | `LEDGER CHECK PASS` |
| `import_batch.py` | `pack <batch.json>` / `register <batch.json> --uploads OUT.json [--twins T.json] [--dry-run]` | Packs an approved 2D batch into sheets and an upload manifest; after the upload, registers the ids. | `PACK <task> PASS`, `REGISTER <task> PASS` |
| `gen_assetids.py` | `[--check]` | Generates `src/shared/Config/AssetIds.lua` from the upload record. `--check` fails on drift. | `PASS: AssetIds.lua matches` |
| `rbxm_ids.py` | `<file.rbxm>...` / `--json OUT` | Lists MeshId / TextureID / Decal ids inside binary `.rbxm` files, offline. | one line per file |
| `prop_clip_json.py` | see `--help` | Writes a prop's clip JSON from its rig contract (§7.7). | `SELFTEST prop_clip_json PASS` |
| `slot_capture.py` | see `--help` | Saves a screenshot from this worktree's Studio slot. | `SLOT_CAPTURE ... PASS` |
| `roblox_cloud.py` | `selftest` / `upload` / `upload-batch` / `status` / `asset` / `publish` / `publish-test` / `luau-test` / `live-config` / `raw` / ... | Open Cloud. The only thing that uses the API key (§4). | `ROBLOX_CLOUD SELFTEST PASS` |
| `register_model.luau` | Studio MCP `execute_luau` | Turns an uploaded Model asset into one bible-id Model, ready for `export_rbxm`. | prints per step |
| `studio_asset_check.luau` | Studio MCP `execute_luau` | The Studio half of the one-asset loop (§7.5). | `ASSET_CHECK <ID> PASS` |

## 2. Generation (Media_Gen)

All generation goes through the `Media_Gen` MCP server. Every call uses `library: "game"`.

How a Media_Gen call works:
- A tool call queues a **job** and returns a `job_id` at once. It never returns bytes.
- Later, call `media_check_job` ONCE. When the job is done it lists the download links.
- Download each file yourself: `curl -L "<url>" -o <path>`.
- Never poll in a loop. Never retry while a job runs. After a timeout, call `media_list_jobs` before you resubmit.
- All jobs share one GPU queue and run one at a time. Queue every job first, then do other work while they render.

A task gets the Media_Gen audio tools only when its plan lists `audio` under `## Needs`.
A task that needs new images lists `images`; the coordinator asks the owner first.

### 2a. 2D images
- **The owner decides first.** New 2D art (icons, textures, decals, portraits, thumbnails, UI art) comes from the owner (for example ChatGPT finals) unless the owner picks Media_Gen for that task.
- Tools: `generate_image` (`model: "klein"` for prompt following, `"krea"` for a more illustrated look; `aspect_ratio`, `megapixels`; `transparent_background: true` for icons; `style_reference` + `style_strength` to keep a set consistent), `edit_image` (1–4 references), `remove_background`, `upscale_image` (x2 / x4).
- `variations` 1–4 per call. Download into `gen/` (git-ignored). Pick by the checklist.
- `transparent_background` / `remove_background` can replace `whitebg_cut.py`. `alpha_check.py` still runs on every result.

### 2b. SFX
- Library first: Roblox-authored audio, then CC0 packs, then generation (PB3 §5).
- Tool: `generate_sfx`. Prompt = the bible §2 SFX line with `[SOUND]` filled in, ending `short, clean, dry, no music, no voice, game sound effect`. `duration_seconds` = the bible length.
- 1 variation per id (3 for key sounds). Download the levelled `.ogg` into `assets/source/sfx/<ID>/gen/<ID>_v<n>.ogg`, then `audio_post.py --kind sfx`.

### 2c. Voice
- Voice lines are always generated, never taken from a library.
- `generate_speech` for one line, `generate_dialogue` for a scene. One file per line, `VO-<SPEAKER>-<nn>.ogg`, under 4 s. Then `audio_post.py --kind voice`.
- Design each speaker once with `voice_description`, then `register_voice` from that job and use `voice=<name>`. Never register a real person's voice. Never use `engine: "breeze"` (not licensed for commercial use).

### 2d. Music
- `generate_bgm` for loops and background music (instrumental). `generate_music` for themes and songs.
- Never `generate_song_personal` (personal library only, not licensed for the game).
- Then `audio_post.py --kind music`.

## 3. Targets

Single source: `docs/ENVIRONMENT.md`. Typical values:
- Icons: author 1024², deliver 256² (items, skills), 128² (status), 64² (minimap). Pack into 1024² sheets (4×4 at 256, 8×8 at 128).
- Badges: 512², Roblox crops a circle. Keep the art inside the inner 90 % circle. Game icon 512². Thumbnails 1920×1080.
- SFX: mono, ≤ 44.1 kHz, ≤ 3 s, peak −1 dBFS, silence trimmed at −50 dB, Vorbis q5.
- Voice: keeps Media_Gen's −18 LUFS (only clipping fails), trimmed at −45 dB with 40 ms room tone.
- Music: stereo, streamed, loudnorm I −16 LUFS / TP −1.5 / LRA 11.

## 4. Upload and register (free only, automation first)

Use `tools/assets/roblox_cloud.py` for everything it can do. The owner clicks only what it cannot do, in one batched ACTION block per task.

The key:
- The Open Cloud key is never in the repo or in a file. Foundry passes it in the env var `ROBLOX_OPEN_CLOUD_KEY` for the run.
- No env var = a clean error, nothing is sent. Never print, echo or copy the key.

The ids:
- Universe and place ids come from `game.toml` `[ids]` (0 = not known yet; commands that need one refuse).
- Anything that would publish to the LIVE universe or place needs `--yes-owner-approved`, and only after the owner said yes for that exact action.
- Data stores, memory stores and Luau execution through `raw` work only on the TEST universe. DELETE, secrets and inventory are always refused.
- Prices, game passes and developer products need the owner's approval of the exact list.

Uploads:
- One asset: `python tools/assets/roblox_cloud.py upload --file F --name N --type audio|decal|model|animation --user-id <U>`.
- A batch: `upload-batch --manifest M.json --user-id <U> --out ids.json` (`manifest = [{"file", "name", "type", "description"}, ...]`).
- `status --operation <id>` polls once. `asset --id <id>` reads state and moderation.
- 2D art needs the owner's approval of the art itself before upload. 3D models, faces and clips follow the game's standing upload rule.
- Not automatable (no key-based API): badges (Creator Hub, about 5 free per experience per day; the next one costs Robux = stop), game icon and thumbnails, game settings, account and 2FA.

Register:
1. `python tools/assets/ledger.py set <ID> uploaded --assetid <id> --sprint <task>`.
2. Put the id in the generator's source:
   - 2D and sounds: `assets/exports/ui192/upload_ids.json` (through `import_batch.py register`).
   - Models: `assets/models/model_ids.json` (`file`, optional `offset`, `faces`, `anims`, and `approved_id` = the approved Model asset id).
3. `python tools/assets/gen_assetids.py` regenerates `src/shared/Config/AssetIds.lua`. That file is generated. Never hand-edit it.

A model re-upload is not in the game until `assets/roblox/<Category>/<ID>.rbxm` is re-registered from the new id
(`register_model.luau`, then `export_rbxm`). With `studio_sync` `mcp_push` or `manual` the model lives in the place:
re-register it in Studio and keep the snapshot as `assets/models/<Category>/<ID>.rbxm` (never a mapped folder; `docs/STUDIO_SYNC.md`). `gen_assetids.py` finds the file there when it is not under `assets/roblox/`; the entry's `file` is the same `<Category>/<ID>.rbxm`. `rbxm_ids.py` lists a file's mesh ids offline to check it.

## 5. Traps (2D and audio)

- Media_Gen returns a `job_id`, not a file. Forgetting the download looks like "the tool made nothing".
- A blind resubmit after a timeout stacks a duplicate job. Call `media_list_jobs` first.
- `alpha_check` INFO lines never fail (dark edge anti-aliasing, a badge rim in the outer ring). Only size, missing alpha, halo > 3 % and pixels outside the circle fail.
- `sprite_pack` reads the id from the **start** of each file name (`ICO-ITEM-POTION_v1.png`). It letterboxes non-square icons and never stretches them.
- A Decal asset (type 13) renders nothing in an ImageLabel. Use its Image twin (type 1): `InsertService:LoadAsset(<decal id>)`, then read the Decal's `Texture`.
- Never insert a library sound into the place. Its id goes to the ledger and `AssetIds.lua`.

## 6. One-id loop (2D and audio)

1. `checklist_from_bible.py <ID>` before anything else.
2. Fill `prompt.txt` from the bible template. Keep the style words as written.
3. Library search, or generate (§2).
4. Pick by the checklist.
5. Post-process: `audio_post.py`, or `whitebg_cut.py` / background removal, plus the circle check for badges.
6. `alpha_check.py`, then open the `.check.png` with vision.
7. One review page for the owner: `contact_sheet.py --html` or `listening_sheet.py`.
8. After the owner approves: upload (§4), `ledger.py set ... uploaded`, `gen_assetids.py`.
9. Commit the explicit paths.

## 7. 3D runbook (Blender 4.5 LTS, headless, `tools/blender/`)

Every Blender tool runs one of two ways (arguments after `--` belong to the tool):
- `blender -b [file.blend] --factory-startup -P tools/blender/<tool>.py -- <args>`
- `python tools/blender/<tool>.py -- <args>` from a Python that has the `bpy` module.

Write the Blender exe path in `docs/ENVIRONMENT.md` once. One command proves all tools:
`python tools/assets/selftest_all.py --blender "<blender.exe>"`.

### 7.1 Conventions (PB4 §7; the tools enforce them)
- 1 Blender unit = 1 stud. Z up. The asset **faces +Y**. Base centre at the world origin.
- Transforms applied (scale 1, rotation 0). ≤ 1 material per mesh. ≤ 20,000 tris per mesh. ≤ 4 bone influences.
- `REF*` (reference planes, `REF_R15`) and `RV_*` (render camera and lights) objects are ignored by every tool.
- `render_views.py`: **front** = camera on +Y looking back at the face. **left** = camera on −X. **top** keeps +Y at the top of the frame.

### 7.2 The Blender tools

| Tool | Command shape | Verdict | Notes |
|---|---|---|---|
| `ref_setup.py` | `-- --json <ID>_ref_vN.json [--out DIR] [--save scene.blend] [--r15]` (`--dry-run` works without bpy) | `REF_SETUP PASS` · `UNSCALED CONCEPT` exit 2 | Crops the sheet into front/side/back and places the `REF_*` image empties. Scale comes only from the json. |
| `ref_iou.py` | `-- --json <ref json> --out DIR [--res 512]` | `REF_IOU <ID> front f side s back b` | Advisory silhouette match against the reference pack. Never pass `--min` in a gate. |
| `mesh_report.py` | `-- --budget-tris N [--size X,Y,Z --tol 0.10] [--json out.json]` | `MESH_REPORT PASS\|FAIL` | Budget, materials, influences, transforms, pivot ±5 %, size ±tol. |
| `render_views.py` | `-- --out <ABS dir> --name <ID> [--res 1024] [--closeup A,B]` | `RENDER_VIEWS PASS: 8 images` | front, back, left, right, top, bottom, q34_front, q34_back. EEVEE, falls back to Workbench. |
| `export_fbx.py` | `-- --out assets/exports/<ID>.fbx [--objects A,B] [--action Clip]` | `EXPORT_FBX PASS\|FAIL` | Refuses without a calibrated `fbx_settings.json` (§7.4). Re-imports to check dimensions ±1 %. |
| `calibrate_export.py` | `-- [--out tmp/fbx_calibration] [--only A,B] [--custom-scale f]` | `CALIBRATE_EXPORT PASS` | Builds the test cube, axis probe and 2-bone rig per candidate setting, plus the owner's ACTION block (`ACTION_OWNER.md`). |
| `palette_remap.py` | see §8 | `PALETTE_REMAP PASS` | Recolours library pieces onto the game's palette atlas. |
| `pack_images.py` | `<file.blend> -- --save <abs .blend>` | `PACK_IMAGES PASS` | Packs textures into the `.blend` so another machine can render it. It has no selftest (`selftest_all.py` does not run it). |
| `envkit.py` | library module | — | Shared geometry, palette and Studio-snippet helpers for environment kit builders. |
| `rig_common.py`, `rig_quadruped.py` | library modules | — | Shared rig-family code for `build_rig_<family>.py` builders (§7.7). |
| `r15_fit.py` | see `--help` | `R15_FIT ... PASS` | Checks that outfits and gear fit the default R15 body in idle, run and attack poses. |
| `retarget_r15.py` | see `--help` | `DUMP PASS` | Turns a library action into per-part R15 poses for a KeyframeSequence. |
| `export_clip_json.py` | see `--help` | `CLIP_JSON PASS` | Reads a clip FBX and writes the clip JSON (§7.7). |
| `_bl.py` | library module | — | Shared helpers (EEVEE id, importers, argument parsing, blocked name check). |

Data files: `fbx_settings.template.json`, `fbx_settings.json` (after calibration), `ref_template.json`,
`r15/r15_block_template.json` (the default R15 block body), `r15/r15_poses.json`, `r15/r15_poses_keyframes.json`.

Games add their own builders: `tools/blender/build_<id>.py` (one per asset or kit) and `build_rig_<family>.py`.
A builder has a plain-Python geometry half (`--plan`, `--preview`, a geometry selftest with negatives)
and a bpy half (`--save`, `--selftest`). `selftest_all.py` runs every `build_*.py` it finds.

### 7.3 `<ID>_ref_vN.json` — the scale companion (bible §2.5)

It lives next to the approved sheet: `assets/source/<cat>/<ID>/ref/<ID>_ref_v<n>.json`.
`ref_align.py` writes it for a §2.6 sheet whose views agree and that has a written target size.
All other sheets stay UNSCALED CONCEPT (`ref_setup.py` exits 2). Template: `tools/blender/ref_template.json`.

```json
{"id": "PRP-CRATE", "sheet": "PRP-CRATE_ref_v1.png", "image_size": [1536, 1024],
 "views": {"front": {"rect": [0, 0, 500, 500], "baseline_y": 445, "silhouette_px": 400},
           "side":  {"rect": [500, 0, 500, 500], "baseline_y": 445, "facing": "left"},
           "back":  {"rect": [1000, 0, 500, 500], "baseline_y": 445}},
 "scale": {"status": "calibrated", "pixels_per_stud": 100.0,
           "target": {"axis": "height", "studs": 4.0, "view": "front",
                      "source": "ASSET_BIBLE.md §2.5 PRP-CRATE height 4 studs"}}}
```

Rules:
- Rects are `[x, y, w, h]` in pixels from the top-left. `baseline_y` is the ground row.
- `side.facing` (`left` or `right`, where the front points in the panel) is required.
- `scale.status` must be `calibrated`. `scale.target.studs` > 0 and a non-empty `scale.target.source` are required.
- Optional: `asymmetry` (`[{"part", "side": "+X"|"-X", "seen_in", "note"}]`), copied into `checklist.md`.
- Anything else = UNSCALED CONCEPT: model to the brief's target size, write `UNSCALED CONCEPT` in `checklist.md`, never measure the drawing.

### 7.4 FBX calibration (PB4 §0) — once per machine, then never guess

`tools/blender/fbx_settings.json` must be measured in Studio before any export.
The kit ships one with the values below (measured through the Open Cloud importer).
Re-run the calibration if an import ever reads the wrong size.

1. `blender -b -P tools/blender/calibrate_export.py` writes `tmp/fbx_calibration/cube_{A,B,C,D}.fbx`, probes, rigs and the ACTION block.
2. Upload the cubes as Models (`roblox_cloud.py upload-batch`) or the owner imports them in Studio (3D Importer, all defaults, Scale Unit = Studs). Read each cube's Size. Exactly one should read **4, 4, 4**.
   - A: `global_scale 1.0, FBX_SCALE_NONE` · B: `0.01, FBX_SCALE_NONE` · C: `1.0, FBX_SCALE_ALL` · D: `0.01, FBX_SCALE_UNITS`.
   - None reads 4: `--custom-scale 0.01*4/S` (S = B's Size) gives candidate E.
3. Copy the winner `tmp/fbx_calibration/fbx_settings.candidate_X.json` to `tools/blender/fbx_settings.json`, set `calibrated` to the date and `evidence` to the evidence line, and commit it.

| key | value |
|---|---|
| `global_scale` | `0.01` (candidate B; Size 4, 4, 4) |
| `apply_unit_scale` | `true` |
| `apply_scale_options` | `FBX_SCALE_NONE` |
| `axis_forward` / `axis_up` | `-Z` / `Y` (no effect in Studio; the importer reads the FBX axis header) |
| `turn_z_180` | `true` — Studio treats Blender −Y as front; the house front is +Y, so `export_fbx.py` turns the export 180° about Z |

### 7.5 One-asset loop (copy into each 3D asset plan)

`$B` = the Blender exe. Every `--out` is an **absolute** path.
The Windows console needs `PYTHONIOENCODING=utf-8` for tools that print `≤` or `—`.

**A. Before modelling**
1. `python tools/assets/checklist_from_bible.py <ID> --sprint <task> --force`. Fill the Intended goal and the Parts list. Open the §2.6 concept with vision.
2. `python tools/assets/ref_align.py <ID>`, then `ref_setup.py --json <ID>_ref_vN.json`. Exit 2 = UNSCALED CONCEPT: write it in `checklist.md` and model to the brief's target size.

**B. Build and look**
3. Write the builder `tools/blender/build_<id>.py` (§7.2). +Y = front, Z up, base centre at the origin, ≤ 1 material per mesh. Part names = the Studio MeshPart names (`Body`, accessories, `Face` if it has a face).
4. Iterate on `--plan` + `--preview` (seconds, no Blender). Then build: `& $B -b --factory-startup -P <builder> -- --save <abs .blend>`. `mesh_report.py` must PASS.
5. `ref_iou.py` numbers go into the evidence (advisory).
6. `render_views.py -- --out <ABS dir>`, then `contact_sheet.py ... --refs <concept png>`. Keep the previous pass's renders for a before/after strip.
7. Look gate: compare concept, renders, `mesh_report` numbers and the bible must-pass list in one vision pass. At most 2 rework passes, then stop and report.

**C. Export and upload**
8. `& $B -b <abs .blend> --factory-startup -P tools/blender/export_fbx.py -- --out <abs assets/exports/<ID>.fbx> --objects <parts>`. Expect `EXPORT_FBX PASS` with the `turned 180°` line. Do not save the `.blend` afterwards.
9. One manifest, one call: `python tools/assets/roblox_cloud.py upload-batch --manifest <json> --user-id <U> --out <ids.json>` (FBX as `model`, face PNGs as `decal`). All must be `moderation=Approved` before you go on.

**D. Studio checks** (Studio MCP, one `execute_luau` per step; take the Studio lock first, in its own call, with the lock tool, and release it right after)
10. Face images: `InsertService:LoadAsset(<decal id>)`; the Decal's `Texture` is the Image id to use.
11. `tools/assets/studio_asset_check.luau` with `CFG.mode = "prep"` (`id, assetId, name, faceImage, target, heroRatio, front`). It imports into `workspace.__AssetCheck`, fixes the importer pivot, sets the visual flags and Box collision, places an R15 dummy and prints `ASSET_CHECK <ID> PASS|FAIL`.
12. Evidence: for `front`, `side`, `back`, `q34`: `mode = "camera"`, then capture the Studio window into `docs/evidence/<task>/`. Open each with vision.
13. `mode = "cleanup"`, always. In Team Create anything left in Workspace is shared and saved.

**E. Records**
14. Evidence lines into `docs/progress/<task>_EVIDENCE_RAW.log`. `.rbxm` under `assets/roblox/` (`register_model.luau`, then `export_rbxm`; with `mcp_push` or `manual`, in the place and a snapshot as `assets/models/<Category>/<ID>.rbxm`, which `gen_assetids.py` reads), an entry in `assets/models/model_ids.json`, then `gen_assetids.py`. `ledger.py set ...`.

### 7.6 Traps (3D)
- `export_fbx.py` **replaces the open scene** with the re-imported FBX for its round-trip check. Run it last, from the saved `.blend`. Never save after it.
- `blender -b <file> -P tool -- args`: the `.blend` goes **before** `-P`.
- With one Action exported, Blender names the FBX stack after the scene, not the Action. The clip name travels in the file name `<Family>_<Clip>.fbx`.
- Blender 4.5 vs 5.x differences live in `_bl.py` (EEVEE id, OBJ importer). 4.4+ Actions are slotted; the tools create the slot implicitly.
- Imported MeshParts carry a **90° X rotation in `PivotOffset`**. Reset it (`p.PivotOffset = CFrame.new(p.PivotOffset.Position)`) before `GetBoundingBox` / `PivotTo`, or the model is measured lying down. `studio_asset_check.luau` and `register_model.luau` do this.
- Direct writes to `MeshPart.CollisionFidelity` from the Studio MCP are silently ignored. Use `AssetService:CreateMeshPartAsync(Content.fromUri(meshId), {CollisionFidelity = Box})` + `part:ApplyMesh(src)`, then restore `TextureID`.
- Fresh uploads answer "Asset content representation is being generated" for about a minute. A capture taken then shows a blank face. Preload with retries first.
- A relative `--out` in `render_views.py` can land under the drive root. Always pass an absolute path.
- Blender's bundled Python has numpy but no Pillow. Run `contact_sheet.py` with the system Python.
- `ref_setup.py` exiting 2 is the UNSCALED CONCEPT rule firing, not a bug to work around.

### 7.7 Rigs and clips

- A rig family = one `tools/blender/build_rig_<family>.py` (plain data + small motion functions) using `rig_common.py`. Bone names follow PB4 §6, so one clip set serves every species in the family.
- `rig_common.BASE_CLIPS` and `EXTENDED_CLIPS` list the clips each family exports. One Action per FBX: `<Family>_<Clip>.fbx`.
- R15 characters use the default R15 block body (`r15/r15_block_template.json`). `retarget_r15.py` turns a library action into R15 poses; `r15_fit.py` checks that gear fits.
- Clips become KeyframeSequences in three steps: the clip FBX → `export_clip_json.py` (rigs) or `prop_clip_json.py` (props) → `tools/lune/clip_to_rbxm.luau` writes the `.rbxm`. Upload it with `roblox_cloud.py upload --type animation`.

## 8. The asset library and palette remap

Third-party packs (CC0 only) live **outside the repo**. Set the folder once:
`{{ENV_PREFIX}}_ASSET_LIBRARY` (or `GAME_ASSET_LIBRARY`) in the environment. Code that needs it reads it with `game_config.env("ASSET_LIBRARY")`.
Never commit library files. Record each pack you use and its licence in the game's third-party notes.

`palette_remap.py` recolours library pieces onto the game's palette atlas:
1. Write the palette JSON once per asset family, e.g. `tools/blender/palettes/base.json`:
   `{"family": "base", "grid": 8, "size": 512, "swatches": [{"name": "sky_blue", "hex": "#2E6FD8"}, ...]}`.
   Take the colours from the bible §1 style lock (`palette_sample.py` helps pick them from approved concepts).
2. Build the atlas: `blender -b -P tools/blender/palette_remap.py -- --palette <json> --make-atlas assets/source/palettes/base_atlas.png`.
3. Remap pieces: `... -- --palette <json> --atlas <png> --in <library>/<pack>/<piece>.glb --out <library>/_work/<piece>.blend`.
4. Each face goes to the nearest swatch. A colour difference above 25 fails: add a swatch or assign by hand. Never accept a wrong colour silently.
