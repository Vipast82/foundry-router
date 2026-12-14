"""mesh_report.py — the numbers before the pictures (PB4 §4): tris, materials, bone influences, size, pivot.

Usage
  blender -b <file.blend> -P tools/blender/mesh_report.py -- --budget-tris 4000 [--size 2,4.5,2 --tol 0.10] [--json out.json] [--piece-pivot]
  blender -b -P tools/blender/mesh_report.py -- --file piece.glb --budget-tris 1500
  blender -b -P tools/blender/mesh_report.py -- --selftest

Checks (each prints PASS/FAIL; exit 1 on any FAIL):
  total tris ≤ --budget-tris (the ENVIRONMENT.md class budget — required, no default)
  every mesh ≤ 20,000 tris (Roblox MeshPart limit)        materials ≤ 1 per mesh (Roblox)
  max bone influences per vertex ≤ 4 (only groups named like a bone of a scene armature)
  transforms applied (scale 1, rotation 0)                 pivot: origin at the base centre (±5 %)
  overall size within --tol of --size (studs, X,Y,Z) when --size is given
REF* (reference planes) and RV_* (render camera) objects are ignored.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _bl  # noqa: E402
import bpy  # noqa: E402
from mathutils import Vector  # noqa: E402

MESH_LIMIT = 20000
MAX_INF = 4


def one(obj, bone_names):
    dg = bpy.context.evaluated_depsgraph_get()
    ev = obj.evaluated_get(dg)
    me = ev.to_mesh()
    me.calc_loop_triangles()
    tris = len(me.loop_triangles)
    ev.to_mesh_clear()
    idx_is_bone = {g.index for g in obj.vertex_groups if g.name in bone_names}
    maxinf = 0
    for v in obj.data.vertices:
        maxinf = max(maxinf, sum(1 for g in v.groups if g.group in idx_is_bone and g.weight > 1e-4))
    corners = [obj.matrix_world @ Vector(c) for c in obj.bound_box]
    return {"name": obj.name, "tris": tris, "materials": len([s for s in obj.material_slots if s.material]),
            "maxInfluences": maxinf, "scale": [round(x, 4) for x in obj.scale],
            "rotation": [round(x, 4) for x in obj.rotation_euler],
            "min": [min(c[i] for c in corners) for i in range(3)], "max": [max(c[i] for c in corners) for i in range(3)],
            "origin": list(obj.matrix_world.translation)}


def report(budget, size=None, tol=0.10, out_json=None, piece_pivot=False):
    bones = {b.name for o in bpy.context.scene.objects if o.type == "ARMATURE" for b in o.data.bones}
    rows = [one(o, bones) for o in _bl.meshes()]
    if not rows:
        raise SystemExit("no meshes in the scene")
    total = sum(r["tris"] for r in rows)
    lo = [min(r["min"][i] for r in rows) for i in range(3)]
    hi = [max(r["max"][i] for r in rows) for i in range(3)]
    dims = [round(hi[i] - lo[i], 3) for i in range(3)]
    ok = True
    for r in rows:
        print(f"MESH {r['name']}: tris={r['tris']} materials={r['materials']} maxInfluences={r['maxInfluences']} scale={r['scale']} rot={r['rotation']}", flush=True)
    ok &= _bl.say(total <= budget, "total tris within the class budget", f"{total} / {budget}")
    big = [r["name"] for r in rows if r["tris"] > MESH_LIMIT]
    ok &= _bl.say(not big, f"every mesh ≤ {MESH_LIMIT} tris", ",".join(big))
    multi = [f"{r['name']}={r['materials']}" for r in rows if r["materials"] > 1]
    ok &= _bl.say(not multi, "≤ 1 material per mesh", ",".join(multi))
    inf = [f"{r['name']}={r['maxInfluences']}" for r in rows if r["maxInfluences"] > MAX_INF]
    ok &= _bl.say(not inf, f"≤ {MAX_INF} bone influences per vertex", ",".join(inf))
    unapplied = [r["name"] for r in rows if any(abs(s - 1) > 1e-3 for s in r["scale"]) or any(abs(a) > 1e-3 for a in r["rotation"])]
    ok &= _bl.say(not unapplied, "transforms applied (scale 1, rotation 0)", ",".join(unapplied))
    # pivot: the model's base centre should sit at the root origin (world 0,0,0 for the asset scene)
    if piece_pivot:
        worst = 0.0
        for r in rows:
            base = [(r["min"][0] + r["max"][0]) / 2, (r["min"][1] + r["max"][1]) / 2, r["min"][2]]
            span_r = max(r["max"][i] - r["min"][i] for i in range(3)) or 1
            worst = max(worst, max(abs(r["origin"][i] - base[i]) for i in range(3)) / span_r)
        ok &= _bl.say(worst <= 0.05, "per-piece pivot: each mesh origin at its own base centre", f"{len(rows)} meshes, worst offset {worst * 100:.1f}% of its size")
    else:
        centre = [(lo[0] + hi[0]) / 2, (lo[1] + hi[1]) / 2, lo[2]]
        span = max(dims) or 1
        off = max(abs(c) for c in centre) / span
        ok &= _bl.say(off <= 0.05, "pivot at the base centre (world origin)", f"base centre {[round(c, 3) for c in centre]} (offset {off * 100:.1f}% of size)")
    if size:
        want = [float(x) for x in size.split(",")]
        err = [abs(d - w) / w for d, w in zip(dims, want) if w > 0]
        ok &= _bl.say(max(err) <= tol, f"size within {tol * 100:.0f}% of the brief", f"{dims} vs {want}")
    else:
        _bl.say(None, "size", f"{dims} studs (no --size given)")
    result = {"total_tris": total, "budget": budget, "dims": dims, "meshes": rows, "result": "PASS" if ok else "FAIL"}
    if out_json:
        with open(out_json, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(result, fh, indent=1, default=float)
    print(f"MESH_REPORT {'PASS' if ok else 'FAIL'}: {len(rows)} meshes, {total} tris, dims {dims}", flush=True)
    return ok, result


def selftest():
    _bl.reset()
    bpy.ops.mesh.primitive_cube_add(size=2, location=(0, 0, 1))
    body = bpy.context.active_object
    body.name = "Body"
    bpy.ops.object.transform_apply(location=True, rotation=True, scale=True)
    body.data.materials.append(bpy.data.materials.new("m"))
    ok_good, r = report(budget=100, size="2,2,2")
    ok_budget, _ = report(budget=6)
    body.data.materials.append(bpy.data.materials.new("m2"))
    ok_mats, _ = report(budget=100)
    body.data.materials.pop()
    body.scale = (2, 1, 1)
    ok_scale, _ = report(budget=100)
    body.scale = (1, 1, 1)
    body.location = (3, 0, 0)
    ok_pivot, _ = report(budget=100)
    body.location = (0, 0, 0)
    ok_piece, _ = report(budget=100, size="2,2,2", piece_pivot=True)
    body.location = (3, 0, 0)
    ok_piece_moved, _ = report(budget=100, piece_pivot=True)
    body.location = (0, 0, 0)
    for v in body.data.vertices:
        v.co.x += 5
    body.data.update()
    ok_piece_off, _ = report(budget=100, piece_pivot=True)
    for v in body.data.vertices:
        v.co.x -= 5
    body.data.update()
    # 5 bone influences on one vertex
    bpy.ops.object.armature_add()
    arm = bpy.context.active_object
    bpy.ops.object.mode_set(mode="EDIT")
    for i in range(4):
        b = arm.data.edit_bones.new(f"B{i}")
        b.head, b.tail = (0, 0, i), (0, 0, i + 1)
    bpy.ops.object.mode_set(mode="OBJECT")
    for name in ["Bone", "B0", "B1", "B2", "B3"]:
        body.vertex_groups.new(name=name).add([0], 0.2, "REPLACE")
    ok_inf, _ = report(budget=100)
    ok = True
    ok &= _bl.say(ok_good and r["total_tris"] == 12, "selftest good cube passes (12 tris, 2x2x2, base-centre pivot)")
    ok &= _bl.say(not ok_budget, "selftest over-budget fails")
    ok &= _bl.say(not ok_mats, "selftest 2 materials fails")
    ok &= _bl.say(not ok_scale, "selftest unapplied scale fails")
    ok &= _bl.say(not ok_pivot, "selftest off-centre pivot fails")
    ok &= _bl.say(ok_piece and ok_piece_moved and not ok_piece_off, "selftest per-piece pivot passes at any object origin and fails an off-centre origin")
    ok &= _bl.say(not ok_inf, "selftest 5 bone influences fails")
    print(f"MESH_REPORT SELFTEST {'PASS' if ok else 'FAIL'}", flush=True)
    return ok


def main():
    a = _bl.args()
    if "--selftest" in a:
        return 0 if selftest() else 1

    def opt(n, d=None):
        return a[a.index(n) + 1] if n in a else d
    if opt("--budget-tris") is None:
        raise SystemExit("--budget-tris <n> is required (the ENVIRONMENT.md class budget)")
    if opt("--file"):
        _bl.reset()
        _bl.import_any(opt("--file"))
    ok, _ = report(int(opt("--budget-tris")), opt("--size"), float(opt("--tol", 0.10)), opt("--json"), piece_pivot="--piece-pivot" in a)
    return 0 if ok else 1


if __name__ == "__main__":
    code = main()
    if code:
        sys.exit(code)
