# PB4 — 3D assets in Blender 4.5 → Roblox

Runbook with every command: `docs/ASSET_PIPELINE.md` §7.
Read with: the bible §1 style lock, the asset's §4 brief and its §2.6 concept row, and the budget class in `docs/ENVIRONMENT.md`.

> **Library first:** check whether a CC0 piece from the asset library can be recoloured (`ASSET_PIPELINE.md` §8) before you build from scratch. The parts kit below is for custom assets and for custom parts added on top of library pieces.

Every tool lives in `tools/blender/`, runs as `blender -b [file] -P tools/blender/<tool>.py -- <args>`, and has `-- --selftest`.
Use the tools. Do not paste replacement code for them.
Builder scripts (`build_<id>.py`) are idempotent, work in a scratch `.blend`, and delete only what they created.

Blender 4.5 bpy rules: EEVEE id via `_bl.eevee_id()`, no `use_auto_smooth`, `temp_override` instead of context dicts, check socket names before you set them.

## 0. Units — calibrate once, then never guess
- 1 Blender unit = 1 Roblox stud.
- `calibrate_export.py` writes four candidate FBX settings (A–D) with a 4 × 4 × 4 cube, an axis probe and a 2-bone rig, plus the ACTION block.
- The cube that reads Size 4, 4, 4 in Studio wins. Its settings go into `tools/blender/fbx_settings.json` (with `calibrated` date and `evidence` line). `export_fbx.py` refuses to export without that file.
- Details and the measured values: `ASSET_PIPELINE.md` §7.4.
- R15 reference: about 5.2 studs tall. `ref_setup.py --r15` adds a 2 × 1 × 5.2 wire box `REF_R15` for scale.

## 1. Reference setup from the approved sheet (`ref_setup.py`)
- **Which sheet:** only the image in bible §2.6 for this id. Open it with vision and read its review notes. A pending row is not approved.
- **Scale:** only from `<ID>_ref_v<n>.json` (written by `tools/assets/ref_align.py`; schema in `ASSET_PIPELINE.md` §7.3).
- No json = UNSCALED CONCEPT (exit 2). Model to the brief's target size and the budget class, and write `UNSCALED CONCEPT` in `checklist.md`. Never measure from the drawing, a decorative ruler or an R15 inset.
- What the tool does: crops the sheet into front/side/back PNGs and places image empties.
  `REF_front` faces +Y (placed at −Y), `REF_back` faces −Y (at +Y), `REF_side` sits on the side its `facing` value needs.
  Display size = the longer crop side ÷ pixels-per-stud. The json's `baseline_y` sits on Z = 0.

## 2. Fast low-poly build: a parametric parts kit
Building from coded primitives is faster and more repeatable than free modelling. Keep everything faceted (flat shading), 6–10 sides per round part.
```python
import bpy

def part(name, kind, size, loc, rot=(0, 0, 0), segs=8):
    if kind == "box":
        bpy.ops.mesh.primitive_cube_add(size=1)
    elif kind == "cyl":
        bpy.ops.mesh.primitive_cylinder_add(vertices=segs, radius=0.5, depth=1)
    elif kind == "ball":
        bpy.ops.mesh.primitive_uv_sphere_add(segments=segs, ring_count=max(4, segs // 2), radius=0.5)
    elif kind == "cone":
        bpy.ops.mesh.primitive_cone_add(vertices=segs, radius1=0.5, depth=1)
    o = bpy.context.active_object
    o.name = name
    o.scale = size
    o.location = loc
    o.rotation_euler = rot
    bpy.ops.object.transform_apply(location=False, rotation=False, scale=True)
    bpy.ops.object.shade_flat()
    return o

# a crate on legs (studs): body, lid, four feet
body = part("Body", "box", (2.0, 2.0, 1.6), (0, 0, 1.0))
lid = part("Lid", "box", (2.2, 2.2, 0.3), (0, 0, 1.95))
```
Then: small `bmesh` vertex moves (taper, flatten), a 1-segment bevel only on silhouette edges, and join parts that never move relative to each other.
**Separate meshes for:** a face plane (expression swap), detachable props, accessories that variants add or remove.
In a real builder, keep the geometry in plain Python (`--plan`, `--preview`) and only the last step in bpy (`ASSET_PIPELINE.md` §7.2).

## 3. Texturing in minutes: one palette atlas, flat colour blocks
- One palette atlas per asset family: 512² for characters, 1024² for environments. A grid of swatches from the bible §1 colours.
- Assign each face to a swatch by collapsing its UVs to the swatch centre. No painting. Every asset in the family shares one texture.
- `palette_remap.py` builds the atlas and remaps library pieces onto it (`ASSET_PIPELINE.md` §8). `envkit.Palette` does the same for kit builders.
```python
def paint_faces(obj, face_indices, swatch_uv):  # swatch_uv = (u, v) centre of the swatch in 0..1
    me = obj.data
    uv = me.uv_layers.get("UVMap") or me.uv_layers.new(name="UVMap")
    for fi in face_indices:
        for li in me.polygons[fi].loop_indices:
            uv.data[li].uv = swatch_uv
```
- A 2–3 tone gradient strip swatch gives big surfaces a soft gradient.
- One material per mesh (Roblox rule).

## 4. Numbers before pixels (`mesh_report.py`)
```bat
blender -b assets\source\props\PRP-CRATE\PRP-CRATE.blend -P tools\blender\mesh_report.py -- --budget-tris 1500 --size 2.2,2.2,2.1 --json assets\source\props\PRP-CRATE\mesh_report.json
```
It prints one line per mesh and PASS/FAIL for:
- total tris ≤ `--budget-tris` (the budget class, required),
- every mesh ≤ 20,000 tris, ≤ 1 material per mesh, ≤ 4 bone influences,
- transforms applied, pivot at the base centre (±5 %), size within `--tol` (default 10 %) of `--size`.

`REF*` and `RV_*` objects are ignored. Any FAIL fails the step: fix and re-run (two rework passes, then stop and report).

## 5. Eight fixed views (`render_views.py`)
```bat
blender -b assets\source\props\PRP-CRATE\PRP-CRATE.blend -P tools\blender\render_views.py -- --out <ABS>\assets\source\props\PRP-CRATE\renders --name PRP-CRATE --closeup Lid
python tools\assets\contact_sheet.py <ABS>\renders\PRP-CRATE_sheet.png <ABS>\renders\PRP-CRATE_*.png --refs <approved concept png> --html docs\evidence\<task>\review.html
```
- 8 orthographic views (front, back, left, right, top, bottom, q34_front, q34_back) at 1024² on a dark neutral background. EEVEE, falls back to Workbench.
- `--closeup` adds front and ¾ views of named objects.
- **The asset faces +Y** (§7), so *front* = camera on +Y looking back at the face.
- Open every PNG and write yes/no per checklist item.

## 6. Rig families — build once, reuse for every species
- **Bone names (all families):** `Root` (at 0,0,0, no influence) → `Pelvis` → `Spine1`, `Spine2` → `Neck` → `Head` (+ `Jaw`, `Ear_L/R`, `Snout` where needed).
  Quadruped legs `FrontLeg_L/R_1..3`, `HindLeg_L/R_1..3` (respect the knee direction). `Tail_1..3`. Birds `Wing_L/R_1..3`. Upright `Arm_L/R_1..3`, `Leg_L/R_1..3`.
  Same names across species = one animation set per family.
- One `tools/blender/build_rig_<family>.py` per family, built on `rig_common.py` (and `rig_quadruped.py` for four-legged families).
- Skin: parent with automatic weights → `vertex_group_limit_total(limit=4)` → `vertex_group_normalize_all()` (via `temp_override`). Rigid props are parented to a bone, not skinned.
- **Clips per family** (in place, 30 fps, one Action each): `rig_common.BASE_CLIPS` (`Idle`, `Walk` / `Hop` / `Fly`, `Run`, `Telegraph`, `Attack`, `Hit`, `Pop`). Extras per species.
- Roblox takes **one animation track per file**: export each Action as its own FBX (`<Family>_<Clip>.fbx`).
- Clip FBX → `export_clip_json.py` → `tools/lune/clip_to_rbxm.luau` → KeyframeSequence `.rbxm` (`ASSET_PIPELINE.md` §7.7).

## 7. Export (`export_fbx.py`) — settings come from the §0 calibration
```bat
blender -b assets\source\props\PRP-CRATE\PRP-CRATE.blend -P tools\blender\export_fbx.py -- --out assets\exports\PRP-CRATE.fbx
blender -b assets\source\rigs\Quad.blend -P tools\blender\export_fbx.py -- --out assets\exports\Quad_Walk.fbx --action Walk
```
- Uses only the calibrated `tools/blender/fbx_settings.json` (§0).
- Pre-flight: transforms applied, ≤ 1 material, ≤ 20k tris per mesh, the named action exists.
- Exports with no leaf bones, embedded textures and face smoothing, then re-imports into an empty scene and checks the dimensions (±1 %).
- The export is turned 180° about Z (`turn_z_180`): Studio's front is Blender −Y, the house front is +Y.
- Conventions it relies on: 1 unit = 1 stud, Z up, **+Y = front**, origin at the base centre, transforms applied.

## 8. In Studio (after the Open Cloud upload)
- Upload with `tools/assets/roblox_cloud.py upload-batch`. The Studio check is `tools/assets/studio_asset_check.luau` through `execute_luau` (take the Studio lock first, in its own call).
- Visual parts: `RenderFidelity = Automatic`, `CollisionFidelity = Box`, `CanCollide/CanTouch/CanQuery = false`, `CastShadow = false` on small parts. Custom rigs get `AnimationController` + `Animator`.
- Capture ≥ 4 angles at gameplay camera distance next to an R15 dummy (scale, pivot, orientation, materials).
- Save the model as `.rbxm` under `assets/roblox/<Category>/<ID>.rbxm` (`register_model.luau`, then `export_rbxm`). With `studio_sync` `mcp_push` or `manual` the model lives in the place: register it in Studio, save the snapshot as `assets/models/<Category>/<ID>.rbxm` instead (never a mapped folder; `gen_assetids.py` reads it there), and list it in `tests/place_instances.json` if a test needs it (`docs/STUDIO_SYNC.md`). Add its entry to `assets/models/model_ids.json`, then run `python tools/assets/gen_assetids.py`. `Config/AssetIds.lua` is generated; never hand-edit it.

## 9. Kits (environment pieces)
- Each piece is its own object. Origin on the snap-grid corner (or the snap point the builder documents). Sizes in whole studs (multiples of 4). Pieces rotate in 90° steps.
- Use `envkit.py` for shared geometry, palette and layout helpers.
- Named anchor points: create Empties named `ATT_<AnchorName>` in Blender and turn them into Attachments in Studio. Anchor names come from the bible.
- Roofs and ceilings are separate objects named `ROOF_*`, so the camera code can fade them.
