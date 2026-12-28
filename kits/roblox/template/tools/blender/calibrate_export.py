"""calibrate_export.py — the PB4 §0 calibration kit: export the 4 x 4 x 4 test cube (and the 2-bone test rig +
an axis probe) once per candidate FBX setting, print the FBX file facts, and print the ONE action block for the owner.

Nothing here guesses the answer: Studio's reading of each cube is the only
evidence that picks the settings (AGENT_RULES: evidence over claims), and every output stays under tmp/ (git-ignored).

Usage
  blender -b -P tools/blender/calibrate_export.py -- [--out tmp/fbx_calibration] [--only A,B] [--custom-scale 0.0357]
      --custom-scale adds candidate E = {global_scale <f>, FBX_SCALE_NONE} (the fallback round when no cube read 4, 4, 4)
  python  tools/blender/calibrate_export.py -- --selftest          (headless bpy; writes to a temp dir)

Outputs (default <repo>/tmp/fbx_calibration/)
  cube.blend, rig.blend, probe.blend              the three test scenes (1 Blender unit = 1 stud)
  cube_<X>.fbx                                    the 4 x 4 x 4 cube, base on the ground, per candidate X
  probe_<X>.fbx                                   2-stud body + nose on +Y + fin on +Z: shows which way "front" lands in Studio
  rig_<X>_Wave.fbx                                2-bone rig (Root -> Spine1) + the single clip "Wave" (30 fps, 30 frames)
  fbx_settings.candidate_<X>.json                 the settings that made X — calibrated=false, so export_fbx.py still refuses them
  ACTION_OWNER.md                                the action block, also printed
  facts.json                                      what each FBX file actually contains (vertex extent, node scale, UnitScaleFactor)

Candidates (distinct FBX file contents; measured with bpy 5.2 and the 4.5 exporter options):
  A  global_scale 1.0  FBX_SCALE_NONE   vertices 4, node scale 100, UnitScaleFactor 1 (cm)   = Blender's default export
  B  global_scale 0.01 FBX_SCALE_NONE   vertices 4, node scale 1,   UnitScaleFactor 1 (cm)
  C  global_scale 1.0  FBX_SCALE_ALL    vertices 4, node scale 1,   UnitScaleFactor 100 (m)
  D  global_scale 0.01 FBX_SCALE_UNITS  vertices 4, node scale 0.01, UnitScaleFactor 100 (m)
  `apply_unit_scale` makes no difference for a default (metres, unit scale 1.0) scene — measured, see facts.json.
  Whatever Studio does with units, at least one candidate reads 4, 4, 4; if none does, the fallback formula in the
  action block turns the measured Size of B into the exact global_scale for one more round.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _bl  # noqa: E402
import bpy  # noqa: E402
import export_fbx  # noqa: E402

ROOT = os.path.abspath(os.path.join(_bl.here(), "..", ".."))
AXES = {"axis_forward": "-Z", "axis_up": "Y", "apply_unit_scale": True}
CANDIDATES = {
    "A": {"global_scale": 1.0, "apply_scale_options": "FBX_SCALE_NONE"},
    "B": {"global_scale": 0.01, "apply_scale_options": "FBX_SCALE_NONE"},
    "C": {"global_scale": 1.0, "apply_scale_options": "FBX_SCALE_ALL"},
    "D": {"global_scale": 0.01, "apply_scale_options": "FBX_SCALE_UNITS"},
}
EXPECTED_FACTS = {  # (node scale, UnitScaleFactor) the exporter writes for a 4-unit cube — asserted by --selftest
    "A": (100.0, 1.0), "B": (1.0, 1.0), "C": (1.0, 100.0), "D": (0.01, 100.0)}
FPS = 30


def settings_for(x):
    s = dict(AXES, **CANDIDATES[x])
    s.update(calibrated=False, evidence="", candidate=x,
             _note="calibration candidate — copy over tools/blender/fbx_settings.json ONLY for the X whose cube reads Size 4, 4, 4 in Studio, then set calibrated to the date and evidence to the log line")
    return s


# ----------------------------------------------------------------------------------------------- test scenes

def build_cube(path):
    _bl.reset()
    bpy.ops.mesh.primitive_cube_add(size=4, location=(0, 0, 2))
    o = bpy.context.active_object
    o.name = "Cube4"
    bpy.ops.object.transform_apply(location=True, rotation=True, scale=True)
    bpy.ops.wm.save_as_mainfile(filepath=path)
    return [round(d, 3) for d in o.dimensions]


def build_probe(path):
    """2-stud cube body, a 1-stud nose cone on +Y (the house 'front'), a thin fin on +Z. One joined mesh, one material."""
    _bl.reset()
    bpy.ops.mesh.primitive_cube_add(size=2, location=(0, 0, 1))
    body = bpy.context.active_object
    body.name = "AxisProbe"
    bpy.ops.mesh.primitive_cone_add(vertices=8, radius1=0.5, depth=1.0, location=(0, 1.5, 1.0), rotation=(-1.5707963, 0, 0))
    nose = bpy.context.active_object
    bpy.ops.mesh.primitive_cube_add(size=1, location=(0, 0, 2.25))
    fin = bpy.context.active_object
    fin.scale = (0.2, 1.0, 0.5)
    for o in (body, nose, fin):
        o.select_set(True)
    bpy.context.view_layer.objects.active = body
    bpy.ops.object.join()
    bpy.ops.object.transform_apply(location=True, rotation=True, scale=True)
    bpy.ops.object.shade_flat()
    bpy.ops.wm.save_as_mainfile(filepath=path)
    return [round(d, 3) for d in body.dimensions]


def build_rig(path):
    """Body: 8-sided cylinder, 1 stud wide, 2 studs tall, base at the origin. Rig: Root (0..1) -> Spine1 (1..2). Clip: Wave."""
    _bl.reset()
    sc = bpy.context.scene
    sc.render.fps = FPS
    sc.frame_start, sc.frame_end = 1, FPS
    bpy.ops.mesh.primitive_cylinder_add(vertices=8, radius=0.5, depth=2.0, location=(0, 0, 1))
    body = bpy.context.active_object
    body.name = "Body"
    bpy.ops.object.transform_apply(location=True, rotation=True, scale=True)
    bpy.ops.object.shade_flat()
    bpy.ops.object.armature_add(location=(0, 0, 0))
    arm = bpy.context.active_object
    arm.name = "Rig"
    arm.data.name = "Rig"
    bpy.ops.object.mode_set(mode="EDIT")
    eb = arm.data.edit_bones
    root = eb[0]
    root.name = "Root"
    root.head, root.tail = (0, 0, 0), (0, 0, 1)
    spine = eb.new("Spine1")
    spine.head, spine.tail = (0, 0, 1), (0, 0, 2)
    spine.parent = root
    spine.use_connect = True
    bpy.ops.object.mode_set(mode="OBJECT")
    low = [v.index for v in body.data.vertices if v.co.z < 1.0]
    high = [v.index for v in body.data.vertices if v.co.z >= 1.0]
    body.vertex_groups.new(name="Root").add(low, 1.0, "REPLACE")
    body.vertex_groups.new(name="Spine1").add(high, 1.0, "REPLACE")
    body.modifiers.new("Armature", "ARMATURE").object = arm
    body.parent = arm
    act = bpy.data.actions.new("Wave")
    arm.animation_data_create()
    arm.animation_data.action = act
    pb = arm.pose.bones["Spine1"]
    pb.rotation_mode = "XYZ"
    for f, x in ((1, 0.0), (15, 0.5236), (30, 0.0)):  # 0 -> 30 deg -> 0 about the bone's X
        pb.rotation_euler.x = x
        pb.keyframe_insert("rotation_euler", frame=f)
    bpy.ops.wm.save_as_mainfile(filepath=path)
    return {"bones": [b.name for b in arm.data.bones], "actions": [a.name for a in bpy.data.actions], "fps": sc.render.fps,
            "frames": sc.frame_end - sc.frame_start + 1, "body_dims": [round(d, 3) for d in body.dimensions]}


# ----------------------------------------------------------------------------------------------- FBX file facts

def fbx_facts(path):
    """What the file says, independent of any importer: vertex extent (file units), node scale, UnitScaleFactor,
    bone count (LimbNode models), animation stacks. Uses Blender's own FBX parser; None when unavailable."""
    try:
        from io_scene_fbx import parse_fbx
    except Exception as e:  # pragma: no cover - Blender build without the FBX add-on
        return {"error": f"io_scene_fbx.parse_fbx unavailable: {e}"}
    root, _ver = parse_fbx.parse(path)
    f = {"vertex_extent": None, "node_scale": None, "unit_scale_factor": None, "bones": [], "anim_stacks": 0, "meshes": 0}

    def walk(e, in_model=False):
        for c in e.elems:
            if c.id == b"Vertices" and c.props:
                v = c.props[0]
                ext = [round(max(v[i::3]) - min(v[i::3]), 4) for i in range(3)]
                f["vertex_extent"] = ext if f["vertex_extent"] is None else [max(a, b) for a, b in zip(f["vertex_extent"], ext)]
            elif c.id == b"Model" and len(c.props) >= 3:
                kind = c.props[2]
                if kind == b"LimbNode":
                    f["bones"].append(c.props[1].split(b"\x00")[0].decode(errors="replace"))
                elif kind == b"Mesh":
                    f["meshes"] += 1
            elif c.id == b"AnimationStack":
                f["anim_stacks"] += 1
            elif c.id == b"P" and c.props and c.props[0] == b"UnitScaleFactor":
                f["unit_scale_factor"] = round(float(c.props[4]), 4)
            elif in_model and c.id == b"P" and c.props and c.props[0] == b"Lcl Scaling":
                f["node_scale"] = round(float(c.props[4]), 4)  # the mesh Model's own scaling (not the Definitions template)
            walk(c, in_model or (c.id == b"Model" and len(c.props) >= 3 and c.props[2] == b"Mesh"))
    walk(root)
    if f["node_scale"] is None and f["meshes"]:
        f["node_scale"] = 1.0  # the exporter omits Lcl Scaling when it is the FBX default (1, 1, 1)
    return f


# ----------------------------------------------------------------------------------------------- the kit

def action_block(out, facts):
    rows = "\n".join(f"| {x} | cube_{x}.fbx | global_scale {CANDIDATES[x]['global_scale']}, {CANDIDATES[x]['apply_scale_options']} | "
                     f"file: vertices {facts[x]['vertex_extent'][0]:g}, node scale {facts[x]['node_scale']:g}, UnitScaleFactor {facts[x]['unit_scale_factor']:g} | Size = __, __, __ |"
                     for x in CANDIDATES if x in facts and facts[x].get("vertex_extent"))
    return f"""## ACTION NEEDED FROM THE OWNER — FBX scale calibration (PB4 §0, once per machine)

**Why only you:** Roblox Studio's 3D Importer is a GUI with no key-based API; the Size it shows for the imported cube is
the only evidence that picks `tools/blender/fbx_settings.json`. Everything else is already done and committed.

**Steps (about 5 minutes):**
1. Open Roblox Studio with any place (a Baseplate is fine). **File > Import** (opens the 3D Importer; recent Studio builds
   also show an **Import 3D** button on the Home/Avatar tab). Leave every importer setting at its default — in particular
   **File Geometry > Scale Unit = Studs** (its default). *(Labels from create.roblox.com/docs/art/modeling/3d-importer;
   check them against your Studio build.)*
2. Import `{os.path.join(out, 'cube_A.fbx')}`. Before clicking Import, note the dimensions the importer shows under **File Geometry**
   (optional, helps diagnose). After import, click the imported MeshPart in the Explorer, read **Properties > Size** and write the
   three numbers into the table below. Repeat for `cube_B.fbx`, `cube_C.fbx`, `cube_D.fbx`.
3. Exactly ONE row should read **4, 4, 4** (±0.05). Call that letter X. Import `probe_X.fbx`: the nose (cone) must point to the
   part's **Front** face (−Z in Studio; select it and look at the Front surface, or compare with a Part whose Front is marked)
   and the fin must point **up** (+Y). Write "nose: front/back/left/right/up/down" and "fin: up/…".
4. Import `rig_X_Wave.fbx` (**Rig General > Rig Type**: leave the auto-pick if it says **Custom**, else set Custom — not R15,
   not No Rig; defaults otherwise). Read the MeshPart's height (Size Y, should be 2 studs) and whether the imported Model holds
   bones **Root** and **Spine1** (Explorer, under the MeshPart) and one animation (the docs only say the importer "supports
   animation data"; where the clip lands — e.g. an AnimSaves folder — is UNVERIFIED: write down what you see).
5. Delete the imported parts (nothing to save).

| X | file | exporter settings | what the file contains | **Studio Size (you fill in)** |
|---|---|---|---|---|
{rows}

**Expected end state:** one letter X with Size 4, 4, 4; the probe's nose at the Front face, fin up; the rig 2 studs tall with
2 bones and 1 animation. If TWO rows read 4, 4, 4, prefer the one whose rig imported correctly, then **B**.
If NO row reads 4, 4, 4: report B's Size (S, S, S) — the session sets `global_scale = 0.01 * 4 / S` with `FBX_SCALE_NONE` for one more
cube: `blender -b -P tools/blender/calibrate_export.py -- --custom-scale <0.01*4/S>` writes cube_E.fbx + candidate_E.json. No guessing.

```text
PASTE THIS TO THE SESSION WHEN DONE
Calibration result: X = <letter>. Sizes: A=<a,a,a> B=<b,b,b> C=<c,c,c> D=<d,d,d>. Probe: nose=<front|...> fin=<up|...>. Rig: height=<n> bones=<Root,Spine1|...> anims=<n>.
the session: (1) quote this line into the task's evidence log; (2) copy tmp/fbx_calibration/fbx_settings.candidate_X.json to
tools/blender/fbx_settings.json, set "calibrated" to today's date and "evidence" to the evidence-log line; (3) if nose != front
or fin != up, STOP and report (axis_forward/axis_up change is a decision, not a guess); (4) re-run
blender -b tmp/fbx_calibration/cube.blend -P tools/blender/export_fbx.py -- --out tmp/fbx_calibration/final_cube.fbx and
blender -b tmp/fbx_calibration/rig.blend -P tools/blender/export_fbx.py -- --out tmp/fbx_calibration/final_rig_Wave.fbx --action Wave,
quote both EXPORT_FBX PASS lines; (5) write the same settings into docs/ASSET_PIPELINE.md (FBX settings).
```
"""


def run(out, only=None):
    os.makedirs(out, exist_ok=True)
    cube_blend, rig_blend, probe_blend = (os.path.join(out, n) for n in ("cube.blend", "rig.blend", "probe.blend"))
    dims = build_cube(cube_blend)
    _bl.say(dims == [4.0, 4.0, 4.0], "test cube is 4 x 4 x 4 Blender units with its base on the ground", str(dims))
    pdims = build_probe(probe_blend)
    _bl.say(None, "axis probe built", f"dims {pdims} (nose on +Y, fin on +Z)")
    rig = build_rig(rig_blend)
    _bl.say(rig["bones"] == ["Root", "Spine1"] and rig["actions"] == ["Wave"], "test rig has bones Root, Spine1 and the single clip Wave", json.dumps(rig))
    facts, ok = {}, True
    for x in (only or list(CANDIDATES)):
        s = settings_for(x)
        with open(os.path.join(out, f"fbx_settings.candidate_{x}.json"), "w", encoding="utf-8", newline="\n") as fh:
            json.dump(s, fh, indent=1)
        results = {}
        for label, blend, kw in (("cube", cube_blend, {}), ("probe", probe_blend, {}), ("rig", rig_blend, {"action": "Wave"})):
            bpy.ops.wm.open_mainfile(filepath=blend)
            name = f"{label}_{x}.fbx" if label != "rig" else f"rig_{x}_Wave.fbx"
            fbx = os.path.join(out, name)
            results[label] = export_fbx.export(fbx, s, **kw)
            ok &= results[label]
            facts[f"{label}_{x}"] = fbx_facts(fbx)
        facts[x] = facts[f"cube_{x}"]
        cf, rf = facts[f"cube_{x}"], facts[f"rig_{x}"]
        _bl.say(all(results.values()), f"candidate {x} exported (cube, probe, rig+Wave)",
                f"cube file: vertices {cf.get('vertex_extent')} node scale {cf.get('node_scale')} UnitScaleFactor {cf.get('unit_scale_factor')}; "
                f"rig file: bones {rf.get('bones')} anim stacks {rf.get('anim_stacks')}")
    with open(os.path.join(out, "facts.json"), "w", encoding="utf-8", newline="\n") as fh:
        json.dump(facts, fh, indent=1)
    block = action_block(out, facts)
    with open(os.path.join(out, "ACTION_OWNER.md"), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(block)
    print(block, flush=True)
    print(f"CALIBRATE_EXPORT {'PASS' if ok else 'FAIL'}: {len(only or CANDIDATES)} candidates in {out} — now the the owner ACTION block above", flush=True)
    return ok, facts


def selftest():
    import tempfile
    tmp = tempfile.mkdtemp(prefix="calibrate_export_")
    ok, facts = run(tmp)
    good = True
    good &= _bl.say(ok, "selftest every candidate exported with export_fbx's pre-flight + round-trip PASS")
    for x, (node, unit) in EXPECTED_FACTS.items():
        f = facts[x]
        good &= _bl.say(f.get("vertex_extent") == [4.0, 4.0, 4.0] and abs(f["node_scale"] - node) < 1e-3 and abs(f["unit_scale_factor"] - unit) < 1e-3,
                        f"selftest cube_{x}.fbx contains vertices 4, node scale {node:g}, UnitScaleFactor {unit:g}", json.dumps(f))
        r = facts[f"rig_{x}"]
        good &= _bl.say(sorted(r["bones"]) == ["Root", "Spine1"] and r["anim_stacks"] == 1 and r["meshes"] == 1,
                        f"selftest rig_{x}_Wave.fbx has 2 bones + 1 animation stack + 1 mesh", json.dumps(r))
    files = sorted(os.listdir(tmp))
    want = ["ACTION_OWNER.md", "cube.blend", "facts.json", "probe.blend", "rig.blend"] + [f"cube_{x}.fbx" for x in CANDIDATES] \
        + [f"fbx_settings.candidate_{x}.json" for x in CANDIDATES] + [f"probe_{x}.fbx" for x in CANDIDATES] + [f"rig_{x}_Wave.fbx" for x in CANDIDATES]
    good &= _bl.say(all(w in files for w in want), f"selftest all {len(want)} kit files written", ",".join(w for w in want if w not in files))
    sigs = {(facts[x]["node_scale"], facts[x]["unit_scale_factor"]) for x in CANDIDATES}
    good &= _bl.say(len(sigs) == len(CANDIDATES), "selftest the candidates are pairwise different FBX files (the Studio reading can tell them apart)", str(sorted(sigs)))
    block = open(os.path.join(tmp, "ACTION_OWNER.md"), encoding="utf-8").read()
    good &= _bl.say("PASTE THIS TO THE SESSION WHEN DONE" in block and "Size = __, __, __" in block, "selftest action block has the paste-back section and the empty Size cells")
    # NEGATIVE control: a candidate file is not a calibrated settings file — export_fbx must refuse it
    try:
        export_fbx.load_settings(os.path.join(tmp, "fbx_settings.candidate_B.json"))
        refused = False
    except SystemExit:
        refused = True
    good &= _bl.say(refused, "selftest NEGATIVE: export_fbx refuses a candidate json (calibrated=false)")
    print(f"CALIBRATE_EXPORT SELFTEST {'PASS' if good else 'FAIL'} ({tmp})", flush=True)
    return good


def main():
    a = _bl.args()
    if "--selftest" in a:
        return 0 if selftest() else 1

    def opt(n, d=None):
        return a[a.index(n) + 1] if n in a else d
    if opt("--custom-scale"):
        CANDIDATES["E"] = {"global_scale": float(opt("--custom-scale")), "apply_scale_options": "FBX_SCALE_NONE"}
    only = [x for x in (opt("--only") or "").split(",") if x] or None
    if opt("--custom-scale") and not only:
        only = ["E"]
    if only and any(x not in CANDIDATES for x in only):
        raise SystemExit(f"--only: unknown candidate(s) {only}; have {list(CANDIDATES)}")
    ok, _ = run(os.path.abspath(opt("--out", os.path.join(ROOT, "tmp", "fbx_calibration"))), only)
    return 0 if ok else 1


if __name__ == "__main__":
    code = main()
    if code:
        sys.exit(code)
