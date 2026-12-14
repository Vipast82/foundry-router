"""prop_clip_json.py — a prop clip in rig.json -> `<ID>_<Clip>.clip.json` for tools/lune/clip_to_rbxm.luau.

The prop half of the clip tool (the rig half is tools/blender/export_clip_json.py):
  this tool writes the clip JSON from the prop's rig contract (assets/source/props/<ID>/rig.json, written by the
  prop builder), tools/lune/clip_to_rbxm.luau turns it into a KeyframeSequence .rbxm, and
  `tools/assets/roblox_cloud.py upload --type animation` publishes that as an Animation asset.

Why not the FBX: a prop's clip is fully described by rig.json (hinge/slide joints with pivots and axes, and
`[time, joint, value]` keys), so no Blender read is needed, and the registered prop is NOT the Blender bone
tree. Measured on PRP-GARRISON / PRP-PERCH-CROSSBOW: Roblox's importer makes every moving part a
Motor6D straight off `RootPart` (flat, C0 = the part's own frame, identity rotation), so a joint chain
(FlagYaw -> FlagTip, Pitch -> String/Dart) does not exist in the model. A Pose names the part its Motor6D
connects and its CFrame is that Motor6D's Transform: Part1 = RootPart * C0 * Transform * C1^-1. For a part
moved by the chain of joints J1..Jn (outermost first, each a rest-space hinge `T(p) R(axis, deg) T(-p)` or slide
`T(axis * studs)`), the wanted world motion is M = J1 * ... * Jn, so Transform = C0^-1 * M * C0. C0 is read
from the registered .rbxm (`--c0 <json>`, see tools/assets/README note below) because it is the importer's,
not the builder's.

Usage:
  python tools/assets/prop_clip_json.py --rig assets/source/props/PRP-GARRISON/rig.json --model PRP-GARRISON \
      --clip FlagSway --c0 .plan/tmp/PRP-GARRISON_c0.json --out assets/exports/PRP-GARRISON/PRP-GARRISON_FlagSway.clip.json
  python tools/assets/prop_clip_json.py --selftest

`--c0` is `{ "<part>": [x, y, z], ... }`: each moving part's Motor6D C0 position (rotation must be identity,
which the tool that wrote it checks). Keys between two key times are interpolated: Catmull-Rom for a looping
clip (the authored sways are sampled sines), linear otherwise (snaps). rig.json `visibility` keys cannot be a
Pose (a KeyframeSequence has no transparency track); they are reported, and the clip's markers carry the moment.
"""

import json
import math
import sys

ND = 6


# ---- 3x4 rigid transforms: (R row-major 3x3, t) acting on column vectors ----------------------------

def ident():
    return ([[1.0, 0, 0], [0, 1.0, 0], [0, 0, 1.0]], [0.0, 0.0, 0.0])


def mul(a, b):
    ra, ta = a
    rb, tb = b
    r = [[sum(ra[i][k] * rb[k][j] for k in range(3)) for j in range(3)] for i in range(3)]
    t = [sum(ra[i][k] * tb[k] for k in range(3)) + ta[i] for i in range(3)]
    return (r, t)


def trans(v):
    return ([[1.0, 0, 0], [0, 1.0, 0], [0, 0, 1.0]], [float(v[0]), float(v[1]), float(v[2])])


def rot(axis, deg):
    x, y, z = axis
    n = math.sqrt(x * x + y * y + z * z)
    x, y, z = x / n, y / n, z / n
    a = math.radians(deg)
    c, s, C = math.cos(a), math.sin(a), 1 - math.cos(a)
    return ([[c + x * x * C, x * y * C - z * s, x * z * C + y * s],
             [y * x * C + z * s, c + y * y * C, y * z * C - x * s],
             [z * x * C - y * s, z * y * C + x * s, c + z * z * C]], [0.0, 0.0, 0.0])


def quat(r):
    """Rotation matrix -> unit quaternion (x, y, z, w), w >= 0 (the order clip_to_rbxm reads)."""
    m = r
    tr = m[0][0] + m[1][1] + m[2][2]
    if tr > 0:
        s = math.sqrt(tr + 1.0) * 2
        w, x, y, z = 0.25 * s, (m[2][1] - m[1][2]) / s, (m[0][2] - m[2][0]) / s, (m[1][0] - m[0][1]) / s
    elif m[0][0] > m[1][1] and m[0][0] > m[2][2]:
        s = math.sqrt(1.0 + m[0][0] - m[1][1] - m[2][2]) * 2
        w, x, y, z = (m[2][1] - m[1][2]) / s, 0.25 * s, (m[0][1] + m[1][0]) / s, (m[0][2] + m[2][0]) / s
    elif m[1][1] > m[2][2]:
        s = math.sqrt(1.0 + m[1][1] - m[0][0] - m[2][2]) * 2
        w, x, y, z = (m[0][2] - m[2][0]) / s, (m[0][1] + m[1][0]) / s, 0.25 * s, (m[1][2] + m[2][1]) / s
    else:
        s = math.sqrt(1.0 + m[2][2] - m[0][0] - m[1][1]) * 2
        w, x, y, z = (m[1][0] - m[0][1]) / s, (m[0][2] + m[2][0]) / s, (m[1][2] + m[2][1]) / s, 0.25 * s
    if w < 0:
        x, y, z, w = -x, -y, -z, -w
    return [x, y, z, w]


# ---- rig.json -> per-frame joint values -------------------------------------------------------------

def joint_motion(j, v):
    if j["kind"] == "hinge":
        p = j["pivot"]
        return mul(mul(trans(p), rot(j["axis"], v)), trans([-p[0], -p[1], -p[2]]))
    if j["kind"] == "slide":
        a = j["axis"]
        return trans([a[0] * v, a[1] * v, a[2] * v])
    raise ValueError("joint %s: kind %r is not hinge/slide" % (j["name"], j["kind"]))


def curve(keys, t, length, loop):
    """Value of one joint's keys at time t (keys sorted [(time, value)])."""
    if not keys:
        return 0.0
    ts = [k[0] for k in keys]
    vs = [k[1] for k in keys]
    if t <= ts[0]:
        return vs[0]
    if t >= ts[-1]:
        return vs[-1]
    i = max(n for n in range(len(ts) - 1) if ts[n] <= t)
    u = (t - ts[i]) / (ts[i + 1] - ts[i])
    if not loop:
        return vs[i] + (vs[i + 1] - vs[i]) * u
    # Catmull-Rom over the loop: the last key (at `length`) repeats the first, so the neighbours wrap
    # past it (v[-1] of segment 0 is v[n-1]; v[n+1] is v[1])
    n = len(vs) - 1
    p1, p2 = vs[i], vs[i + 1]
    p0 = vs[i - 1] if i > 0 else vs[n - 1]
    p3 = vs[i + 2] if i + 2 <= n else vs[1]
    return 0.5 * ((2 * p1) + (-p0 + p2) * u + (2 * p0 - 5 * p1 + 4 * p2 - p3) * u * u
                  + (-p0 + 3 * p1 - 3 * p2 + p3) * u * u * u)


def chains(model):
    """part -> [joint, ...] outermost first, from the joints' part0/part1 links."""
    by_child = {j["part1"]: j for j in model["joints"]}
    out = {}
    for part in model["parts"]:
        chain, cur = [], part
        while cur in by_child:
            chain.insert(0, by_child[cur])
            cur = by_child[cur]["part0"]
        if chain:
            out[part] = chain
    return out


def build(model_id, model, clip_name, c0):
    clip = model["clips"][clip_name]
    fps, frames, length, loop = clip["fps"], clip["frames"], clip["length"], bool(clip.get("loop"))
    keys = {}
    for t, joint, v in clip["keys"]:
        keys.setdefault(joint, []).append((float(t), float(v)))
    for k in keys.values():
        k.sort()
    names = {j["name"] for j in model["joints"]}
    unknown = sorted(set(keys) - names)
    if unknown:
        raise ValueError("%s %s: keys for unknown joints %s" % (model_id, clip_name, unknown))
    moved = {p: ch for p, ch in chains(model).items() if any(j["name"] in keys for j in ch)}
    missing = sorted(p for p in moved if p not in c0)
    if missing:
        raise ValueError("%s: no Motor6D C0 for moving part(s) %s" % (model_id, missing))
    samples = []
    for f in range(frames + 1):
        t = f / fps
        poses = {}
        for part, chain in sorted(moved.items()):
            m = ident()
            for j in chain:
                m = mul(m, joint_motion(j, curve(keys.get(j["name"], []), t, length, loop)))
            c = c0[part]
            tf = mul(mul(trans([-c[0], -c[1], -c[2]]), m), trans(c))
            r = quat(tf[0])
            if max(abs(v) for v in tf[1]) < 1e-9 and abs(r[3] - 1) < 1e-12:
                continue  # rest: a missing Pose means the rest value
            poses[part] = {"c": [round(v, ND) for v in tf[1]], "r": [round(v, ND) for v in r]}
        samples.append({"f": f, "poses": poses})
    markers = {}
    for name, fr in (clip.get("marker_frames") or {}).items():
        markers.setdefault(name, []).append(int(fr))
    for entry in clip.get("markers") or []:
        tm, name = entry[0], entry[1]
        if name not in markers:
            markers[name] = [int(round(tm * fps))]
    bones = ["RootPart"] + sorted(moved)
    return {
        "_what": "prop clip: per-part Motor6D Transforms of one prop clip, for tools/lune/clip_to_rbxm.luau. "
                 "Generated by tools/assets/prop_clip_json.py from rig.json; do not edit.",
        "bones": bones,
        "clip": clip_name,
        "duration": length,
        "family": model_id,
        "fps": fps,
        "frames": frames,
        "loop": loop,
        "markers": markers,
        "parents": {p: "RootPart" for p in sorted(moved)},
        "samples": samples,
        "source": "rig.json",
        "stem": model_id,
        "visibility_not_posed": clip.get("visibility") or [],
    }


def apply(tf, p):
    r, t = tf
    return [sum(r[i][k] * p[k] for k in range(3)) + t[i] for i in range(3)]


def selftest():
    fails = 0

    def check(ok, what):
        nonlocal fails
        print(("PASS" if ok else "FAIL") + " prop_clip_json " + what)
        fails += 0 if ok else 1

    hinge = {"name": "H", "kind": "hinge", "pivot": [1.0, 2.0, 3.0], "axis": [0, 1, 0]}
    m = joint_motion(hinge, 90)
    check(all(abs(a - b) < 1e-9 for a, b in zip(apply(m, [1, 2, 3]), [1, 2, 3])), "a hinge keeps its pivot fixed")
    check(all(abs(a - b) < 1e-9 for a, b in zip(apply(m, [2, 2, 3]), [1, 2, 2])), "+90 about +Y turns +X into -Z")
    q = quat(rot([1, 0, 0], 60)[0])
    check(abs(q[0] - math.sin(math.radians(30))) < 1e-9 and abs(q[3] - math.cos(math.radians(30))) < 1e-9,
          "quaternion of 60 deg about +X is (sin30, 0, 0, cos30)")
    model = {
        "parts": {"Base": {}, "Arm": {}, "Tip": {}},
        "joints": [{"name": "A", "kind": "hinge", "part0": "Base", "part1": "Arm", "pivot": [0, 0, 0], "axis": [0, 1, 0]},
                   {"name": "B", "kind": "slide", "part0": "Arm", "part1": "Tip", "axis": [0, 0, -1]}],
        "clips": {"X": {"fps": 10, "frames": 10, "length": 1.0, "loop": False,
                        "keys": [[0, "A", 0], [1, "A", 90], [0, "B", 0], [1, "B", 2]], "markers": [[0.5, "Mid"]]}},
    }
    c0 = {"Arm": [1.0, 0, 0], "Tip": [1.0, 0, -1.0]}
    out = build("T", model, "X", c0)
    check(len(out["samples"]) == 11 and out["samples"][0]["poses"] == {}, "11 samples, frame 0 at rest (no Poses)")
    last = out["samples"][-1]["poses"]
    # Tip at rest (1,0,-1) slides 2 along -Z -> (1,0,-3), then A turns it 90 about +Y: (x,z) -> (z,-x) = (-3,0,-1)
    r, t = last["Tip"]["r"], last["Tip"]["c"]
    tf = (rot([0, 1, 0], 90)[0], t)
    world = apply(mul(trans(c0["Tip"]), tf), [0, 0, 0])
    check(all(abs(a - b) < 1e-5 for a, b in zip(world, [-3, 0, -1])), "a chained slide+hinge lands the child part where the chain puts it")
    check(out["markers"] == {"Mid": [5]}, "marker time -> frame")
    try:
        build("T", model, "X", {"Arm": [0, 0, 0]})
        check(False, "a moving part without C0 is refused")
    except ValueError:
        check(True, "a moving part without C0 is refused")
    print("SELFTEST prop_clip_json %s" % ("PASS" if fails == 0 else "FAIL"))
    return fails == 0


def main(a):
    if "--selftest" in a:
        return 0 if selftest() else 1
    get = lambda n: a[a.index(n) + 1]
    rig = json.load(open(get("--rig"), encoding="utf-8"))
    model_id, clip = get("--model"), get("--clip")
    c0 = json.load(open(get("--c0"), encoding="utf-8"))
    out = build(model_id, rig["models"][model_id], clip, c0)
    with open(get("--out"), "w", encoding="utf-8", newline="\n") as fh:
        json.dump(out, fh, separators=(",", ":"), sort_keys=True)
        fh.write("\n")
    moved = sorted({p for s in out["samples"] for p in s["poses"]})
    print("PROP-CLIP %s_%s frames=%d loop=%s parts=%s markers=%s visibility(not posed)=%d -> %s" % (
        model_id, clip, out["frames"], out["loop"], ",".join(moved), out["markers"],
        len(out["visibility_not_posed"]), get("--out")))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
