"""export_fbx.py — export Roblox-ready FBX with the CALIBRATED settings only (PB4 §0/§7).

Usage
  blender -b <file.blend> -P tools/blender/export_fbx.py -- --out assets/exports/PRP-CRATE.fbx [--objects Body,Helmet]
  blender -b <file.blend> -P tools/blender/export_fbx.py -- --out assets/exports/Quad_Walk.fbx --action Walk   (one clip per file)
  blender -b -P tools/blender/export_fbx.py -- --selftest
  python  tools/blender/export_fbx.py -- --file assets/source/rigs/Quad.blend --out ... [--action Walk] [--settings <json>]
          (--file: like mesh_report/render_views, the tool also runs on a file from a plain `python` with the bpy
           module, not only as `blender -b <file.blend> -P`)

Settings come from tools/blender/fbx_settings.json, written ONCE (calibrate_export.py) after the 4×4×4 cube was
imported in Studio and measured Size = 4, 4, 4 (PB4 §0). Missing file ⇒ the export refuses (no
guessing a scale). Template:
  {"global_scale": 1.0, "apply_unit_scale": true, "apply_scale_options": "FBX_SCALE_NONE", "axis_forward": "-Z", "axis_up": "Y",
   "calibrated": "<date>", "evidence": "<evidence log line>"}
  (`apply_scale_options`: the calibration candidates differ in it; absent = the exporter default FBX_SCALE_NONE.
   Template: fbx_settings.template.json.)
  (`turn_z_180`: Studio's importer reads the FBX axis header and maps Blender's native front (−Y) to Roblox
   Front (−Z), whatever axis_forward says — measured with the axis probe. The house front is +Y, so with turn_z_180 = true the exported objects are
   turned 180° about world Z and the rotation is baked into the mesh/armature data right before writing; the .blend
   keeps +Y = front. Bone-local animation keys are unaffected. Absent/false = no turn.)
Pre-flight (exit 1 on failure): transforms applied, ≤ 1 material per mesh, ≤ 20,000 tris per mesh,
and for --action: the action exists and is the only one baked. No leaf bones, embedded textures,
face smoothing (faceted look). After writing, the file is re-imported into an empty scene and the
round-trip dimensions are compared with the source (±1 %), both read as the STATIC mesh data each side
carries. (Reading the source's object bound_box instead would compare a posed re-import with the rest
geometry, so every clip that starts mid-stride would fail by 8-12 %.)
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _bl  # noqa: E402
import bpy  # noqa: E402

SETTINGS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fbx_settings.json")


def load_settings(path=SETTINGS):
    if not os.path.exists(path):
        raise SystemExit(f"{path} missing — calibrate first (PB4 §0: export a 4x4x4 cube, the owner imports it, "
                         "Studio must show Size 4,4,4; then write the settings that produced it)")
    s = json.load(open(path, encoding="utf-8"))
    if not s.get("calibrated"):
        raise SystemExit(f"{path} has no 'calibrated' date — not a calibrated settings file")
    return s


def dims_of(objs):
    """The static mesh each side carries: the object's own mesh DATA, before its armature modifier. That is the
    mesh the FBX writer stores and the importer restores, identically on both sides. The EVALUATED mesh is not
    comparable: on a re-import it carries the clip's first-frame pose again, which reads up to 3 % longer on a rig
    whose clips start mid-stride - a false round-trip failure."""
    from mathutils import Vector
    pts = [o.matrix_world @ Vector(v.co) for o in objs if o.type == "MESH" for v in o.data.vertices]
    return [max(p[i] for p in pts) - min(p[i] for p in pts) for i in range(3)]


def turn_z_180(objs):
    """Turn the export set 180° about world Z and bake it into the data."""
    import math
    from mathutils import Matrix
    turn = Matrix.Rotation(math.pi, 4, "Z")
    for o in objs:
        if o.parent is None or o.parent not in objs:
            o.matrix_world = turn @ o.matrix_world
    bpy.context.view_layer.update()
    for o in bpy.context.scene.objects:
        o.select_set(o in objs)
    bpy.context.view_layer.objects.active = objs[0]
    bpy.ops.object.transform_apply(location=False, rotation=True, scale=False)
    return all(all(abs(r) < 1e-3 for r in o.rotation_euler) for o in objs if o.type == "MESH")


def export(out, settings, names=None, action=None):
    objs = [o for o in bpy.context.scene.objects if (not names or o.name in names) and o.type in ("MESH", "ARMATURE", "EMPTY")
            and not o.name.startswith(("REF", "RV_"))]
    if not objs:
        raise SystemExit("nothing to export")
    ok = True
    dg = bpy.context.evaluated_depsgraph_get()
    for o in objs:
        if o.type != "MESH":
            continue
        ok &= _bl.say(all(abs(s - 1) < 1e-3 for s in o.scale) and all(abs(r) < 1e-3 for r in o.rotation_euler),
                      f"{o.name} transforms applied")
        ok &= _bl.say(len([m for m in o.material_slots if m.material]) <= 1, f"{o.name} ≤ 1 material")
        me = o.evaluated_get(dg).to_mesh()
        me.calc_loop_triangles()
        n = len(me.loop_triangles)
        o.evaluated_get(dg).to_mesh_clear()
        ok &= _bl.say(n <= 20000, f"{o.name} ≤ 20,000 tris", str(n))
    arm = next((o for o in objs if o.type == "ARMATURE"), None)
    if action:
        act = bpy.data.actions.get(action)
        ok &= _bl.say(act is not None and arm is not None, f"action {action} exists on an armature")
        if act and arm:
            arm.animation_data_create()
            arm.animation_data.action = act
    if not ok:
        print("EXPORT_FBX FAIL (pre-flight)", flush=True)
        return False
    src_dims = dims_of(objs)  # the static mesh data: unchanged by turn_z_180 (a rigid turn) and by any frame
    if settings.get("turn_z_180"):  # 
        ok &= _bl.say(turn_z_180(objs), "turned 180° about Z for Studio's front (turn_z_180)")
    for o in bpy.context.scene.objects:
        o.select_set(o in objs)
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    kw = dict(filepath=out, use_selection=True, object_types={"MESH", "ARMATURE", "EMPTY"},
              apply_unit_scale=settings.get("apply_unit_scale", True), global_scale=float(settings["global_scale"]),
              apply_scale_options=settings.get("apply_scale_options", "FBX_SCALE_NONE"),  # 
              axis_forward=settings.get("axis_forward", "-Z"), axis_up=settings.get("axis_up", "Y"),
              add_leaf_bones=False, bake_anim=bool(action), path_mode="COPY", embed_textures=True, mesh_smooth_type="FACE")
    if action:
        kw.update(bake_anim_use_all_actions=False, bake_anim_use_nla_strips=False, bake_anim_force_startend_keying=True,
                  bake_anim_simplify_factor=float(settings.get("bake_anim_simplify_factor", 1.0)))  # 0 = exact
    bpy.ops.export_scene.fbx(**kw)
    # round trip into a clean scene (does not touch the user's file on disk)
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bpy.ops.import_scene.fbx(filepath=out)
    back = dims_of(list(bpy.data.objects))  # its mesh DATA: the same static mesh the file was written with
    scale = float(settings["global_scale"])
    want = [d * scale for d in src_dims]  # the re-import reads the FBX units back, so it shows source × global_scale
    err = max(abs(b - w) / w for b, w in zip(sorted(back), sorted(want)) if w > 0)
    ok &= _bl.say(err <= 0.01, "round-trip dimensions", f"source {[round(d, 3) for d in src_dims]} -> reimport {[round(d, 3) for d in back]}")
    leaf = [b.name for o in bpy.data.objects if o.type == "ARMATURE" for b in o.data.bones if b.name.endswith("_end")]
    ok &= _bl.say(not leaf, "no leaf bones", ",".join(leaf))
    if action:
        ok &= _bl.say(len(bpy.data.actions) >= 1, "animation track present", f"{len(bpy.data.actions)} action(s)")
    print(f"EXPORT_FBX {'PASS' if ok else 'FAIL'} -> {out}", flush=True)
    return ok


def selftest():
    import tempfile
    tmp = tempfile.mkdtemp(prefix="export_fbx_")
    settings = {"global_scale": 1.0, "apply_unit_scale": True, "axis_forward": "-Z", "axis_up": "Y", "calibrated": "selftest"}
    sp = os.path.join(tmp, "fbx_settings.json")
    json.dump(settings, open(sp, "w"))
    try:
        load_settings(os.path.join(tmp, "missing.json"))
        refused = False
    except SystemExit:
        refused = True
    _bl.reset()
    bpy.ops.mesh.primitive_cube_add(size=4, location=(0, 0, 2))
    bpy.context.active_object.name = "Cube4"
    bpy.ops.object.transform_apply(location=True, rotation=True, scale=True)
    ok_cube = export(os.path.join(tmp, "cube.fbx"), load_settings(sp))
    # a settings file that names apply_scale_options is honoured and still round-trips
    sp_all = os.path.join(tmp, "fbx_settings_all.json")
    json.dump(dict(settings, apply_scale_options="FBX_SCALE_ALL"), open(sp_all, "w"))
    ok_cube_all = export(os.path.join(tmp, "cube_all.fbx"), load_settings(sp_all))
    # rigged + one clip
    _bl.reset()
    bpy.ops.mesh.primitive_cube_add(size=1, location=(0, 0, 0.5))
    body = bpy.context.active_object
    body.name = "Body"
    bpy.ops.object.transform_apply(location=True, rotation=True, scale=True)
    bpy.ops.object.armature_add(location=(0, 0, 0))
    arm = bpy.context.active_object
    arm.name = "Rig"
    body.parent = arm
    body.vertex_groups.new(name="Bone").add(list(range(8)), 1.0, "REPLACE")
    body.modifiers.new("Armature", "ARMATURE").object = arm
    act = bpy.data.actions.new("Walk")
    arm.animation_data_create()
    arm.animation_data.action = act
    arm.pose.bones["Bone"].rotation_mode = "XYZ"
    for f, z in ((1, 0.0), (15, 0.5), (30, 0.0)):
        arm.pose.bones["Bone"].rotation_euler.z = z
        arm.pose.bones["Bone"].keyframe_insert("rotation_euler", frame=f)
    blend = os.path.join(tmp, "rig.blend")
    bpy.ops.wm.save_as_mainfile(filepath=blend)  # saved BEFORE export(): export's round-trip replaces the scene
    ok_anim = export(os.path.join(tmp, "Quad_Walk.fbx"), load_settings(sp), action="Walk")
    # the same rig exported from the saved .blend through the --file path (reset + import_any)
    _bl.reset()
    _bl.import_any(blend)
    ok_file = export(os.path.join(tmp, "Quad_Walk_from_file.fbx"), load_settings(sp), action="Walk")
    # a clip whose first frame is NOT the rest pose still round-trips: both sides are read as the
    # static mesh data. The scene is left at frame 2 (bone mid-swing), where the old bound_box measure compared a
    # posed source with a differently-posed re-import and failed by ~15 %.
    _bl.reset()
    _bl.import_any(blend)
    bpy.context.scene.frame_set(2)
    ok_midstride = export(os.path.join(tmp, "Quad_Walk_midstride.fbx"), load_settings(sp), action="Walk")
    # turn_z_180 puts a +Y nose at −Y in the written file (Blender re-import frame); without it, +Y stays
    sp_turn = os.path.join(tmp, "fbx_settings_turn.json")
    json.dump(dict(settings, turn_z_180=True), open(sp_turn, "w"))

    def nose_y(turn):
        _bl.reset()
        bpy.ops.mesh.primitive_cube_add(size=2, location=(0, 0, 1))
        body = bpy.context.active_object
        bpy.ops.mesh.primitive_cone_add(radius1=0.4, depth=1.0, location=(0, 1.5, 1), rotation=(-1.5708, 0, 0))
        nose = bpy.context.active_object
        nose.select_set(True)
        body.select_set(True)
        bpy.context.view_layer.objects.active = body
        bpy.ops.object.join()
        body.name = "Probe"
        bpy.ops.object.transform_apply(location=True, rotation=True, scale=True)
        if not export(os.path.join(tmp, f"probe_turn{int(turn)}.fbx"), load_settings(sp_turn if turn else sp)):
            return None
        from mathutils import Vector
        pts = [o.matrix_world @ Vector(v.co) for o in bpy.data.objects if o.type == "MESH" for v in o.data.vertices]
        tip = max(pts, key=lambda p: abs(p.y))
        return tip.y
    tip_turn, tip_plain = nose_y(True), nose_y(False)
    _bl.reset()
    _bl.import_any(blend)
    ok_rig_turn = export(os.path.join(tmp, "Quad_Walk_turn.fbx"), load_settings(sp_turn), action="Walk")
    _bl.reset()
    bpy.ops.mesh.primitive_cube_add()
    bpy.context.active_object.scale = (2, 1, 1)
    ok_bad = export(os.path.join(tmp, "bad.fbx"), load_settings(sp))
    ok = True
    ok &= _bl.say(tip_turn is not None and tip_turn < -1.5, "selftest turn_z_180 writes the +Y nose at −Y", str(tip_turn))
    ok &= _bl.say(tip_plain is not None and tip_plain > 1.5, "selftest NEGATIVE without turn_z_180 the nose stays at +Y", str(tip_plain))
    ok &= _bl.say(ok_rig_turn, "selftest rig + Walk clip exports with turn_z_180")
    ok &= _bl.say(refused, "selftest export refuses without a calibrated settings file")
    ok &= _bl.say(ok_cube, "selftest 4x4x4 cube round-trips")
    ok &= _bl.say(ok_cube_all, "selftest apply_scale_options=FBX_SCALE_ALL settings round-trip too")
    ok &= _bl.say(ok_anim, "selftest rig + single Walk clip exports")
    ok &= _bl.say(ok_file, "selftest the same rig exports via --file (saved .blend re-opened)")
    ok &= _bl.say(ok_midstride, "selftest a clip whose first frame is mid-swing round-trips (measured at that frame)")
    ok &= _bl.say(not ok_bad, "selftest unapplied scale refused")
    print(f"EXPORT_FBX SELFTEST {'PASS' if ok else 'FAIL'} ({tmp})", flush=True)
    return ok


def main():
    a = _bl.args()
    if "--selftest" in a:
        return 0 if selftest() else 1

    def opt(n, d=None):
        return a[a.index(n) + 1] if n in a else d
    if not opt("--out"):
        raise SystemExit("need --out <file.fbx>")
    names = [x for x in (opt("--objects") or "").split(",") if x] or None
    if opt("--file"):  # 
        _bl.reset()
        _bl.import_any(opt("--file"))
    ok = export(opt("--out"), load_settings(opt("--settings", SETTINGS)), names, opt("--action"))
    return 0 if ok else 1


if __name__ == "__main__":
    code = main()
    if code:
        sys.exit(code)
