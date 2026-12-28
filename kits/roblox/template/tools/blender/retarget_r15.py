"""retarget_r15.py - KayKit Rig_Medium animation -> Roblox R15 joint poses (the R15 jig).

An R15 character is the default R15 block body (tools/blender/r15/r15_block_template.json, measured), animated by
Motor6D joints. This tool turns one KayKit action into the per-part Poses a KeyframeSequence needs, in the
`<Stem>_<Clip>.clip.json` format that tools/lune/clip_to_rbxm.luau reads (the same path as export_clip_json.py).

How (pure Python core, no Blender; the bpy half only reads bone matrices out of the FBX):
  1. Axes. KayKit's armature space is Y-up, character +Z forward, ".l" bones on +X. Roblox: -Z forward,
     left parts on -X. The two differ by a 180 deg turn about Y: C = diag(-1, 1, -1) (a rotation, so a
     rotation matrix R maps to C R C and a point p to C p).
  2. World delta. For a mapped bone, D = W_posed * W_rest^T (both in Roblox axes, so the bone's own roll
     cancels). Torso, head and legs use D as the R15 part's world orientation (R15's rest is all identity,
     legs hang down in both rigs).
  3. Arm alignment. KayKit rests in a T-pose, R15 arms hang down. Q = the minimal rotation taking the
     KayKit upper-arm rest direction to (0,-1,0); the whole arm chain uses O = D * Q^T. At rest the R15 arm
     is T-posed, the KayKit arm hanging down gives the identity.
  4. Joint pose = O(parent part)^T * O(part), a quaternion in the joint's own axes (R15 joint frames are not
     rotated, template note). Only LowerTorso (Root joint) gets a translation: the hips head's change from
     rest, in Roblox axes, times the leg scale (R15 hip-to-ankle / KayKit upper-leg-head-to-foot-head).
  5. Report: per clip the bone map, the max segment-direction error in degrees (R15 forward kinematics vs
     the KayKit posed bone positions; bound MAX_DIR_ERR_DEG), the end-effector position error (INFO) and the
     foot slide in contact frames (INFO). A clip over the bound is HAND-KEYED, never silently shipped.

Usage (Blender only reads the FBX; the math is plain Python):
  "<blender>" -b --factory-startup -P tools/blender/retarget_r15.py -- --dump <fbx> --out <json>
        every action of the FBX -> a retarget input json (rest + per-frame bone matrices)
  python tools/blender/retarget_r15.py -- --retarget <dump.json> --action <name> --out <clip.json> ...
  python tools/blender/retarget_r15.py -- --selftest      (pure Python; also runs under -b -P)
"""
import json
import math
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
TEMPLATE = os.path.join(HERE, "r15", "r15_block_template.json")

MAX_DIR_ERR_DEG = 10.0  # T1 bound: a clip whose worst segment direction is further off is HAND-KEYED
CONTACT_RISE_M = 0.03  # a KayKit ankle within this height of its rest height is in ground contact (metres)
ND = 5

C_AXES = ((-1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, -1.0))
DOWN = (0.0, -1.0, 0.0)

# R15 part -> parent part (the Pose tree) and the KayKit bone that drives it.
PARENT = {
    "HumanoidRootPart": None,
    "LowerTorso": "HumanoidRootPart",
    "UpperTorso": "LowerTorso",
    "Head": "UpperTorso",
}
BONE_MAP = {"LowerTorso": "hips", "UpperTorso": "chest", "Head": "head"}
for _side, _kk in (("Left", "l"), ("Right", "r")):
    PARENT.update({
        _side + "UpperArm": "UpperTorso", _side + "LowerArm": _side + "UpperArm", _side + "Hand": _side + "LowerArm",
        _side + "UpperLeg": "LowerTorso", _side + "LowerLeg": _side + "UpperLeg", _side + "Foot": _side + "LowerLeg",
    })
    BONE_MAP.update({
        _side + "UpperArm": "upperarm." + _kk, _side + "LowerArm": "lowerarm." + _kk, _side + "Hand": "hand." + _kk,
        _side + "UpperLeg": "upperleg." + _kk, _side + "LowerLeg": "lowerleg." + _kk, _side + "Foot": "foot." + _kk,
    })
ARM_PARTS = [p + s for p in ("Left", "Right") for s in ("UpperArm", "LowerArm", "Hand")]
# The R15 part order a parent always precedes its child.
ORDER = ["HumanoidRootPart", "LowerTorso", "UpperTorso", "Head"] + [
    side + n for side in ("Left", "Right") for n in ("UpperArm", "LowerArm", "Hand", "UpperLeg", "LowerLeg", "Foot")]
# R15 joint that moves each part (template "joints" child -> joint name), for the FK pivots.
JOINT_OF = {"LowerTorso": "Root", "UpperTorso": "Waist", "Head": "Neck"}
for _side in ("Left", "Right"):
    JOINT_OF.update({
        _side + "UpperArm": _side + "Shoulder", _side + "LowerArm": _side + "Elbow", _side + "Hand": _side + "Wrist",
        _side + "UpperLeg": _side + "Hip", _side + "LowerLeg": _side + "Knee", _side + "Foot": _side + "Ankle",
    })
# Bones read out of the FBX (the mapped ones plus the weapon slots the marker rule uses).
USED_BONES = sorted(set(BONE_MAP.values()) | {"handslot.l", "handslot.r"})
# Segment pairs for the direction error: (R15 part whose pivot starts it, KayKit bone at its start, bone at its end,
# R15 part whose pivot ends it).
SEGMENTS = [(side + a, side + b, ka + "." + k, kb + "." + k)
            for side, k in (("Left", "l"), ("Right", "r"))
            for a, b, ka, kb in (("UpperArm", "LowerArm", "upperarm", "lowerarm"), ("LowerArm", "Hand", "lowerarm", "hand"),
                                 ("UpperLeg", "LowerLeg", "upperleg", "lowerleg"), ("LowerLeg", "Foot", "lowerleg", "foot"))]


# ---- small linear algebra (3-vectors as tuples, 3x3 matrices as 3 row tuples) -----------------------------

def madd_vec(a, b):
    return (a[0] + b[0], a[1] + b[1], a[2] + b[2])


def vsub(a, b):
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def vscale(a, s):
    return (a[0] * s, a[1] * s, a[2] * s)


def vdot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def vcross(a, b):
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def vlen(a):
    return math.sqrt(vdot(a, a))


def vnorm(a):
    n = vlen(a)
    return (a[0] / n, a[1] / n, a[2] / n) if n > 1e-12 else (0.0, 0.0, 0.0)


def mmul(a, b):
    return tuple(tuple(sum(a[i][k] * b[k][j] for k in range(3)) for j in range(3)) for i in range(3))


def mT(a):
    return tuple(tuple(a[j][i] for j in range(3)) for i in range(3))


def mvec(a, v):
    return tuple(sum(a[i][k] * v[k] for k in range(3)) for i in range(3))


IDENT = ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0))


def conj(m):
    """KayKit armature-space rotation -> Roblox axes (C R C, C is its own inverse)."""
    return mmul(mmul(C_AXES, m), C_AXES)


def cvec(v):
    return mvec(C_AXES, v)


def axis_angle(axis, ang):
    x, y, z = vnorm(axis)
    c, s = math.cos(ang), math.sin(ang)
    t = 1.0 - c
    return ((t * x * x + c, t * x * y - s * z, t * x * z + s * y),
            (t * x * y + s * z, t * y * y + c, t * y * z - s * x),
            (t * x * z - s * y, t * y * z + s * x, t * z * z + c))


def min_rotation(a, b):
    """The smallest rotation taking direction a onto direction b."""
    a, b = vnorm(a), vnorm(b)
    d = max(-1.0, min(1.0, vdot(a, b)))
    ax = vcross(a, b)
    if vlen(ax) < 1e-9:
        if d > 0:
            return IDENT
        pick = (1.0, 0.0, 0.0) if abs(a[0]) < 0.9 else (0.0, 1.0, 0.0)
        return axis_angle(vcross(a, pick), math.pi)
    return axis_angle(ax, math.acos(d))


def to_quat(m):
    """3x3 rotation -> (x, y, z, w), w >= 0."""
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
    n = math.sqrt(x * x + y * y + z * z + w * w)
    x, y, z, w = x / n, y / n, z / n, w / n
    if w < 0:
        x, y, z, w = -x, -y, -z, -w
    return (x, y, z, w)


def angle_between(a, b):
    d = max(-1.0, min(1.0, vdot(vnorm(a), vnorm(b))))
    return math.degrees(math.acos(d))


def is_identity(q, c):
    return abs(q[0]) < 2e-5 and abs(q[1]) < 2e-5 and abs(q[2]) < 2e-5 and abs(q[3] - 1.0) < 2e-5 and all(abs(v) < 2e-5 for v in c)


# ---- the retarget core -----------------------------------------------------------------------------------

def load_template(path=TEMPLATE):
    tpl = json.load(open(path, encoding="utf-8"))
    return {"hip_height": tpl["hipHeight"], "pivots": {k: tuple(v["pivot"]) for k, v in tpl["joints"].items()},
            "top": max(p["pos"][1] + p["size"][1] / 2.0 for p in tpl["parts"].values())}


def head_dir(rest, bone):
    """A bone's rest direction (head -> tail) in Roblox axes."""
    return cvec(vsub(tuple(rest[bone]["tail"]), tuple(rest[bone]["head"])))


class Setup:
    """Everything fixed by the KayKit rest pose + the R15 template: the arm alignment Q and the leg scale."""

    def __init__(self, rest, tpl):
        self.rest = rest
        self.tpl = tpl
        self.q = {}
        piv = tpl["pivots"]
        for side, k in (("Left", "l"), ("Right", "r")):
            def kk_dir(a, b):
                return cvec(vsub(tuple(rest[b]["head"]), tuple(rest[a]["head"])))
            ua = min_rotation(kk_dir("upperarm." + k, "lowerarm." + k), vsub(piv[side + "Elbow"], piv[side + "Shoulder"]))
            la = min_rotation(kk_dir("lowerarm." + k, "hand." + k), vsub(piv[side + "Wrist"], piv[side + "Elbow"]))
            self.q[side + "UpperArm"] = ua
            self.q[side + "LowerArm"] = la
            self.q[side + "Hand"] = la
            ul = min_rotation(kk_dir("upperleg." + k, "lowerleg." + k), vsub(piv[side + "Knee"], piv[side + "Hip"]))
            ll = min_rotation(kk_dir("lowerleg." + k, "foot." + k), vsub(piv[side + "Ankle"], piv[side + "Knee"]))
            self.q[side + "UpperLeg"] = ul
            self.q[side + "LowerLeg"] = ll
        r15_leg = piv["LeftHip"][1] - piv["LeftAnkle"][1]
        kk_leg = cvec(tuple(rest["upperleg.l"]["head"]))[1] - cvec(tuple(rest["foot.l"]["head"]))[1]
        self.scale = r15_leg / kk_leg
        self.rest_hips = cvec(tuple(rest["hips"]["head"]))


def orientations(setup, frame):
    """R15 part -> world orientation (3x3) for one KayKit frame."""
    out = {"HumanoidRootPart": IDENT}
    for part in ORDER[1:]:
        b = BONE_MAP[part]
        d = mmul(conj(frame[b]["R"]), mT(conj(setup.rest[b]["R"])))
        out[part] = mmul(d, mT(setup.q[part])) if part in setup.q else d
    return out


def poses_of(setup, frame):
    """One frame -> {part: {"c": [x,y,z], "r": [qx,qy,qz,qw]}} (identity joints omitted) and the orientations."""
    orient = orientations(setup, frame)
    poses = {}
    for part in ORDER[1:]:
        local = mmul(mT(orient[PARENT[part]]), orient[part])
        trans = (0.0, 0.0, 0.0)
        if part == "LowerTorso":
            trans = vscale(vsub(cvec(tuple(frame["hips"]["head"])), setup.rest_hips), setup.scale)
        q = to_quat(local)
        c = [round(v, ND) for v in trans]
        if not is_identity(q, c):
            poses[part] = {"c": c, "r": [round(v, ND) for v in q]}
    return poses, orient


def fk_pivots(setup, orient, trans):
    """Joint pivot world positions of the posed R15 (HRP frame, studs) by forward kinematics."""
    piv = setup.tpl["pivots"]
    pos = {"Root": madd_vec(piv["Root"], trans)}
    for part in ORDER[2:]:
        j = JOINT_OF[part]
        pj = JOINT_OF[PARENT[part]]
        pos[j] = madd_vec(pos[pj], mvec(orient[PARENT[part]], vsub(piv[j], piv[pj])))
    return pos


def measure(setup, rest, frames):
    """Per clip: max segment-direction error (deg), max end-effector position error (studs), foot slide (studs)."""
    piv = setup.tpl["pivots"]
    max_dir, max_end, worst = 0.0, 0.0, ""
    contact_prev = {}
    slide = 0.0
    for fr in frames:
        orient = orientations(setup, fr)
        trans = vscale(vsub(cvec(tuple(fr["hips"]["head"])), setup.rest_hips), setup.scale)
        pos = fk_pivots(setup, orient, trans)
        for pa, pb, ka, kb in SEGMENTS:
            ja = JOINT_OF[pa]
            jb = JOINT_OF[pb]
            r15 = vsub(pos[jb], pos[ja])
            kk = cvec(vsub(tuple(fr[kb]["head"]), tuple(fr[ka]["head"])))
            err = angle_between(r15, kk)
            if err > max_dir:
                max_dir, worst = err, "%s->%s" % (pa, pb)
        hips0 = cvec(tuple(fr["hips"]["head"]))
        for side, k in (("Left", "l"), ("Right", "r")):
            for part, bone in (("Hand", "hand." + k), ("Foot", "foot." + k)):
                tip = pos[JOINT_OF[side + part]]
                kk_rel = vscale(vsub(cvec(tuple(fr[bone]["head"])), hips0), setup.scale)
                r15_rel = vsub(tip, pos["Root"])
                max_end = max(max_end, vlen(vsub(r15_rel, kk_rel)) / max(setup.tpl["top"], 1e-6))
        for side, k in (("Left", "l"), ("Right", "r")):
            y = cvec(tuple(fr["foot." + k]["head"]))[1] - cvec(tuple(rest["foot." + k]["head"]))[1]
            tip = pos[side + "Ankle"]
            if y < CONTACT_RISE_M:
                prev = contact_prev.get(side)
                if prev is not None:
                    slide = max(slide, math.hypot(tip[0] - prev[0], tip[2] - prev[2]))
                contact_prev[side] = tip
            else:
                contact_prev[side] = None
    return {"max_dir_err_deg": round(max_dir, 2), "worst_segment": worst,
            "max_end_effector_err_frac": round(max_end, 3), "foot_slide_max_step_studs": round(slide, 3)}


def peak_frame(frames, bones=("handslot.l", "handslot.r")):
    """The frame whose weapon-hand slot moves fastest (the Impact / Cast / Release marker rule)."""
    best, at = -1.0, 0
    for i in range(1, len(frames)):
        v = max(vlen(vsub(tuple(frames[i][b]["head"]), tuple(frames[i - 1][b]["head"]))) for b in bones)
        if v > best:
            best, at = v, i
    return at


def retarget_clip(setup, rest, frames, name, fps, loop, marker_names, fam="R15"):
    """frames: the KayKit frames of one action (frame 0 = the action's first frame). -> (clip json dict, report)."""
    samples = []
    for i, fr in enumerate(frames):
        poses, _ = poses_of(setup, fr)
        samples.append({"f": i, "poses": poses})
    n = len(frames) - 1
    at = peak_frame(frames) if marker_names else 0
    markers = {m: [at] for m in marker_names}
    rep = measure(setup, rest, frames)
    rep["frames"] = n
    rep["marker_frame"] = at if marker_names else None
    rep["bone_map"] = {p: BONE_MAP[p] for p in ORDER[1:]}
    rep["verdict"] = "RETARGETED" if rep["max_dir_err_deg"] <= MAX_DIR_ERR_DEG else "HAND-KEYED"
    clip = {
        "_what": "R15 clip: per-part R15 Poses retargeted from KayKit Rig_Medium by tools/blender/retarget_r15.py; do not edit.",
        "family": fam, "clip": name, "fps": fps, "frames": n, "duration": round(n / float(fps), 6), "loop": bool(loop),
        "bones": list(ORDER), "parents": {p: PARENT[p] for p in ORDER}, "markers": markers, "samples": samples,
    }
    return clip, rep


# ---- the bpy half: read the FBX ---------------------------------------------------------------------------

def dump_fbx(fbx_path, out_path):
    import bpy  # noqa: PLC0415

    bpy.ops.wm.read_factory_settings(use_empty=True)
    bpy.ops.import_scene.fbx(filepath=fbx_path)
    arms = [o for o in bpy.data.objects if o.type == "ARMATURE"]
    if len(arms) != 1:
        raise SystemExit("DUMP FAIL %s: %d armatures" % (fbx_path, len(arms)))
    arm = arms[0]
    fps = int(bpy.context.scene.render.fps)

    def pack(pb_or_bone, posed):
        if posed:
            m = pb_or_bone.matrix
            return {"R": [list(r) for r in m.to_3x3()], "head": list(pb_or_bone.head)}
        m = pb_or_bone.matrix_local
        return {"R": [list(r) for r in m.to_3x3()], "head": list(pb_or_bone.head_local), "tail": list(pb_or_bone.tail_local)}

    names = sorted(set(USED_BONES) | {"hips", "chest", "head"})
    # the Y-up armature space: undo the object's own import rotation so numbers stay in the FBX frame
    rest = {n: pack(arm.data.bones[n], False) for n in names}
    actions = {}
    ad = arm.animation_data_create()
    for act in bpy.data.actions:
        short = act.name.split("|")[-1]
        if short.lower().startswith("t-pose") or short.endswith("_Pose"):
            continue
        ad.action = act
        if hasattr(ad, "action_slot") and getattr(act, "slots", None):
            ad.action_slot = act.slots[0]
        start, end = int(round(act.frame_range[0])), int(round(act.frame_range[1]))
        frames = []
        for f in range(start, end + 1):
            bpy.context.scene.frame_set(f)
            bpy.context.view_layer.update()
            frames.append({n: pack(arm.pose.bones[n], True) for n in names})
        actions[short] = frames
    doc = {"source": os.path.basename(fbx_path), "fps": fps, "rest": rest, "actions": actions}
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(doc, fh, separators=(",", ":"))
    print("DUMP PASS %s -> %s actions=%d fps=%d" % (os.path.basename(fbx_path), out_path, len(actions), fps), flush=True)


# ---- selftest (pure Python, with negative controls) -----------------------------------------------------

def _tup(m):
    return tuple(tuple(r) for r in m)


def _synthetic():
    """A KayKit-shaped rest pose in the FBX frame (Y-up, +Z forward, .l on +X) built from the measured numbers."""
    def bone(head, tail, roll_dir=None):
        d = vnorm(vsub(tail, head))
        # a bone matrix whose Y axis is the bone direction (any orthonormal completion is fine, D cancels it)
        r = min_rotation((0.0, 1.0, 0.0), d)
        return {"R": [list(row) for row in r], "head": list(head), "tail": list(tail)}
    rest = {
        "hips": bone((0, 0.406, 0), (0, 0.606, 0)), "chest": bone((0, 0.973, 0), (0, 1.229, 0)),
        "head": bone((0, 1.241, 0), (0, 1.498, 0)),
    }
    for k, sx in (("l", 1.0), ("r", -1.0)):
        rest["upperarm." + k] = bone((sx * 0.212, 1.107, 0), (sx * 0.454, 1.107, 0))
        rest["lowerarm." + k] = bone((sx * 0.454, 1.107, 0), (sx * 0.713, 1.107, 0))
        rest["hand." + k] = bone((sx * 0.787, 1.107, 0), (sx * 0.899, 1.107, 0))
        rest["upperleg." + k] = bone((sx * 0.171, 0.519, 0), (sx * 0.171, 0.292, 0))
        rest["lowerleg." + k] = bone((sx * 0.171, 0.292, 0), (sx * 0.171, 0.145, 0))
        rest["foot." + k] = bone((sx * 0.171, 0.145, 0), (sx * 0.171, 0.026, 0.096))
        rest["handslot." + k] = bone((sx * 0.883, 1.049, 0), (sx * 0.883, 1.049, 0.112))
    return rest


def _pose_frame(rest, rot_by_bone):
    """A frame where each named bone's orientation is rotated by a FBX-frame world rotation (about the rest head)."""
    fr = {}
    for b, d in rest.items():
        r = rot_by_bone.get(b)
        fr[b] = {"R": b_rot(d["R"], r) if r else d["R"], "head": list(d["head"])}
    return fr


def b_rot(rm, r):
    return [list(row) for row in mmul(r, _tup(rm))]


def selftest():
    ok_all = True

    def say(cond, label, detail=""):
        nonlocal ok_all
        ok_all = ok_all and bool(cond)
        print("%s %s%s" % ("PASS" if cond else "FAIL", label, (" - " + detail) if detail else ""), flush=True)
        return cond

    tpl = load_template()
    say(abs(tpl["hip_height"] - 2.192) < 1e-6 and 5.3 < tpl["top"] < 5.6, "template loads (hipHeight, top)", str(tpl["top"]))
    say(set(BONE_MAP) | {"HumanoidRootPart"} == set(PARENT) and len(ORDER) == 16, "bone map covers the 15 R15 parts + root")
    rest = _synthetic()
    setup = Setup(rest, tpl)
    def _is_rotation(m):
        mm = mmul(m, mT(m))
        return all(abs(mm[i][j] - (1.0 if i == j else 0.0)) < 1e-6 for i in range(3) for j in range(3))

    say(all(p in setup.q and _is_rotation(setup.q[p]) for p in ARM_PARTS),
        "arm alignment Q built for both arms as rotation matrices")
    # leg scale: R15 hip-to-ankle 1.93 over KayKit 0.374
    say(abs(setup.scale - (2.192 - 0.262) / (0.519 - 0.145)) < 1e-6, "leg scale = R15 hip-ankle / KayKit hip-ankle", "%.3f" % setup.scale)

    # 1. the KayKit rest pose -> arms T-posed (90 deg about Z), everything else identity
    poses, _ = poses_of(setup, _pose_frame(rest, {}))
    say(set(poses) == {"LeftUpperArm", "RightUpperArm", "LeftLowerArm", "RightLowerArm"},
        "rest pose: the shoulders and elbows carry the T-pose, nothing else", ",".join(sorted(poses)))
    ang = 2 * math.degrees(math.acos(min(1.0, poses["LeftUpperArm"]["r"][3])))
    say(abs(ang - 57.2) < 0.5, "rest pose: the R15 shoulder is turned out to the KayKit T (90 - the R15 arm splay)", "%.2f deg" % ang)
    # 2. both arms swung down (D = Q): arm poses vanish
    frame = _pose_frame(rest, {})
    for k in ("l", "r"):
        side = "Left" if k == "l" else "Right"
        for b, part in (("upperarm." + k, "UpperArm"), ("lowerarm." + k, "LowerArm"), ("hand." + k, "Hand")):
            frame[b]["R"] = b_rot(rest[b]["R"], conj(setup.q[side + part]))  # Roblox -> FBX frame is conj again
    poses, _ = poses_of(setup, frame)
    say(not poses, "arms in the R15 rest pose: no pose at all", ",".join(sorted(poses)))
    # 3. a hips translation scales by the leg scale and uses Roblox axes (up stays up, KayKit forward -> -Z)
    fr = _pose_frame(rest, {})
    fr["hips"]["head"] = [0.0, 0.406 - 0.1, 0.05]
    poses, _ = poses_of(setup, fr)
    c = poses["LowerTorso"]["c"]
    say(abs(c[1] + 0.1 * setup.scale) < 1e-4 and abs(c[2] + 0.05 * setup.scale) < 1e-4, "hips drop/forward: scaled, Roblox axes", str(c))
    # 4. a KayKit left-knee flexion lands on R15 LeftLowerLeg as a rotation about Roblox X
    fr = _pose_frame(rest, {"lowerleg.l": axis_angle((1, 0, 0), math.radians(60))})
    poses, _ = poses_of(setup, fr)
    pl = poses.get("LeftLowerLeg")
    say(pl is not None and abs(2 * math.degrees(math.acos(pl["r"][3])) - 60.0) < 0.1 and abs(pl["r"][1]) < 1e-6 and abs(pl["r"][2]) < 1e-6,
        "a 60 deg knee fold maps to a 60 deg X-axis pose on LeftLowerLeg", str(pl))
    # 5. measure: a clean clip is under the bound; NEGATIVE: a rest pose whose mapped part is turned wrongly is over it
    good = [_pose_frame(rest, {}) for _ in range(3)]
    rep = measure(setup, rest, good)
    say(rep["max_dir_err_deg"] <= MAX_DIR_ERR_DEG, "measure: rest frames are inside the direction bound", str(rep["max_dir_err_deg"]))
    # positions of the KayKit bones follow their rotation in a real clip; model that: rotate the arm chain 50 deg about Z
    swung = _pose_frame(rest, {})
    rz = axis_angle((0, 0, 1), math.radians(50))
    for b in ("upperarm.l", "lowerarm.l", "hand.l"):
        swung[b]["R"] = b_rot(rest[b]["R"], rz)
    sh = tuple(rest["upperarm.l"]["head"])
    for b in ("lowerarm.l", "hand.l"):
        swung[b]["head"] = list(madd_vec(sh, mvec(rz, vsub(tuple(rest[b]["head"]), sh))))
    rep = measure(setup, rest, [swung])
    say(rep["max_dir_err_deg"] <= MAX_DIR_ERR_DEG, "measure: a swung arm whose bones moved rigidly stays inside the bound", str(rep["max_dir_err_deg"]))
    broken = _pose_frame(rest, {})
    for b in ("upperarm.l", "lowerarm.l", "hand.l"):
        broken[b]["R"] = b_rot(rest[b]["R"], rz)   # rotations changed, positions did not: a lying retarget
    rep_bad = measure(setup, rest, [broken])
    say(rep_bad["max_dir_err_deg"] > MAX_DIR_ERR_DEG, "NEGATIVE: bone rotations that disagree with bone positions exceed the bound", str(rep_bad["max_dir_err_deg"]))
    # 6. marker rule: the frame with the fastest weapon hand
    moving = []
    for i in range(6):
        f = _pose_frame(rest, {})
        f["handslot.r"]["head"] = [-0.883, 1.049, 0.0 + (0.5 if i >= 4 else 0.05 * i)]
        moving.append(f)
    say(peak_frame(moving) == 4, "marker rule picks the fastest weapon-hand frame", str(peak_frame(moving)))
    # 7. the clip dict honours the clip_to_rbxm contract (one root, every bone reaches it, samples 0..frames)
    clip, rep = retarget_clip(setup, rest, moving, "Attack_Test", 30, False, ["Impact"])
    roots = [p for p, par in clip["parents"].items() if par is None]
    say(roots == ["HumanoidRootPart"] and len(clip["samples"]) == clip["frames"] + 1 and clip["markers"] == {"Impact": [4]},
        "clip json: one root, frames+1 samples, marker placed", str(clip["markers"]))
    say(rep["verdict"] == "RETARGETED", "report verdict RETARGETED for an in-bound clip")
    # 8. NEGATIVE: an unmapped bone map entry is caught
    saved = dict(BONE_MAP)
    try:
        BONE_MAP["Head"] = "nope"
        try:
            poses_of(setup, _pose_frame(rest, {}))
            say(False, "NEGATIVE: a wrong bone map must raise")
        except KeyError:
            say(True, "NEGATIVE: a wrong bone map raises")
    finally:
        BONE_MAP.clear()
        BONE_MAP.update(saved)
    print("RETARGET_R15 SELFTEST %s" % ("PASS" if ok_all else "FAIL"), flush=True)
    return ok_all


def main():
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else sys.argv[1:]
    if "--selftest" in argv:
        sys.exit(0 if selftest() else 1)
    if "--dump" in argv:
        dump_fbx(argv[argv.index("--dump") + 1], argv[argv.index("--out") + 1])
        return
    print(__doc__)
    sys.exit(2)


if __name__ == "__main__":
    main()
