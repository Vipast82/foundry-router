---
name: roblox-blender-asset
description: Build, check and ship one 3D asset (model, rig, clips) for a Roblox game on the Foundry kit with the headless Blender tools in tools/blender - the conventions (+Y front, studs, budgets), the one-asset loop, sides by axis, how Blender runs (the pool), export, upload and the 3D traps. Load at the start of every 3D asset sprint.
---

# Blender asset (kit games)

The full runbook is `docs/ASSET_PIPELINE.md` (its Blender section). When this card and the runbook disagree, the runbook wins; report the disagreement. The game's own asset rules (palette, style, budgets on top of these) are in `docs/rules/GAME_RULES.md`.

## Conventions (the tools enforce them)
- 1 Blender unit = 1 stud. The asset **faces +Y**, Z up, base centre at the origin.
- Transforms applied (scale 1, rotation 0).
- At most 1 material per mesh, 20,000 tris per mesh and 4 bone influences.
- `REF*` and `RV_*` objects are ignored by every tool.
- Named parts = the Studio MeshPart names (for example `Body`, accessories, `Face`).
- **Sides by axis, never "left/right":** in the FRONT panel of a concept sheet, the model's **+X is on screen-left**. Write `+X` / `-X` in plans, checklists and notes.

## How Blender runs
- If the kickoff has a **BLENDER RUNS ON A POOL** or **ON STUDIO SLOT** line, use its command wherever the runbook says `blender`, with the same arguments. The plain Blender executable is denied then.
- Several models: one guard run per model with `--bg` (its own `--name`, its own output paths), then `python tools/guard/run.py --wait <log>` for each. Exit 75 = every worker was busy: retry once, then report it.
- Every `--out` is an **absolute** path inside the worktree.
- Set `PYTHONIOENCODING=utf-8` for tools that print non-ASCII signs.

## The one-asset loop
1. **Before modelling:** read the brief and open the concept image with vision. Calibrate a reference pack with `tools/blender/ref_setup.py`. If the concept has no scale, model to the brief's target size and say so; never measure the drawing. Write a short note: sizes (with their source), palette hex, details the views do not show, rig and budget, and every place where the spec and the views disagree.
2. **Build and look:** one builder script per asset, with a plain-Python geometry core (`--plan`, `--preview`, a selftest with negatives) and a bpy half (`--save`). Iterate on the preview, then build, then `tools/blender/mesh_report.py` must PASS (budget, size within 10 %, pivot, transforms). `ref_iou.py` numbers go into the evidence (advisory; never pass `--min` in a gate). `render_views.py -- --out <absolute dir>` gives the look-gate frames; keep the previous pass for a before/after.
3. **Look gate:** concept vs renders vs `mesh_report` numbers vs the brief's must-pass list, with at most 2 rework passes. The independent asset judge looks after you: your gate is the first pass, not the verdict.
4. **Rig and clips (when needed):** `rig_common.py`, `rig_quadruped.py`, `r15_fit.py`, `retarget_r15.py`, `export_clip_json.py`.
5. **Export and upload:** `tools/blender/export_fbx.py -- --out <abs path>.fbx --objects <parts>` must print `EXPORT_FBX PASS`. Then `python tools/assets/roblox_cloud.py upload-batch --manifest <json>`; every item must be `moderation=Approved` before you go on. Uploads follow the game's rules and the owner's standing approval.
6. **Studio check:** take the studio lock (`python tools/coord/lock.py acquire studio <ID> "<what>" --owner <session id>`) in its own call, place the asset in the TEST place, capture front / side / back / three-quarter, clean up, release the lock.
7. **Records:** raw lines into the sprint's evidence log, evidence images committed under the `game.toml` evidence folder, the new asset id through the game's asset id generator (never hand-edit the generated id module).

## Traps
See `references/blender-traps.md` before your first export. The two that cost most: `export_fbx.py` replaces the open scene, so run it last and never save the `.blend` after it; imported MeshParts carry a 90 degree X rotation in `PivotOffset`, so reset it before `GetBoundingBox` / `PivotTo`.

## References
- `references/blender-traps.md` - the 3D traps, with the fix for each.
- `references/THIRD_PARTY_NOTICES.md` - no third-party text in this skill.
