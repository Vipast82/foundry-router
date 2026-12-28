"""r15_fit.py — R15 template, key poses and the rigid-accessory clipping check (pure Python, no Blender).

For every outfit or visible-gear asset on an R15 character: accessories must fit a real default R15 template and
show no clipping in the idle, run and attack poses (asset bible §4).

Data (tools/blender/r15/):
  r15_block_template.json  the R15 'Block' body as 15 boxes + 15 joints + accessory attachments, ROBLOX axes
                           (status says whether it was measured in Studio; see its _note)
  r15_poses.json           key poses as joint angles (degrees, BLENDER axes; see its _note)

What the check does: every accessory piece is a closed triangle mesh in character space (Blender axes: X right,
Y forward, Z up, feet on Z = 0, the character faces +Y), welded RIGIDLY to one R15 part ("mount"). For each
pose the body is posed by forward kinematics, each piece follows its mount, and the piece's surface is
sampled (vertices + a barycentric grid, default spacing 0.05 studs). A sample that lies inside any OTHER body
part's box deeper than --tol (default 0.03 studs) is a clip — unless it is still within SKIN (0.06) of its own
mount box (there the body already intersects itself: a bent knee, a raised thigh inside the pelvis; the piece
is no worse than the bare body), or the sample is also inside another
closed piece of the same outfit (then the clip is hidden under that piece, e.g. the shorts' bottom face
inside a thigh that wears its own shorts sleeve). Piece-vs-piece pairs named by the builder (e.g. the
hammer vs the helm) are checked the same way against the other piece's solid. Box corners poking through a
large flat face are caught because the face itself is sampled densely.

Usage
  python tools/blender/r15_fit.py -- --check tools/blender/build_ch_<name>.py [--variant single|split]
         [--poses idle,run_a] [--tol 0.03] [--spacing 0.05] [--json out.json]
  python tools/blender/r15_fit.py -- --describe          # template summary (heights, joint pivots)
  python tools/blender/r15_fit.py -- --selftest          # synthetic pieces incl. NEGATIVE controls
Builder contract (--check): the module defines clip_pieces(template, variant) -> {name: {"mount": part,
  "verts": [(x,y,z)...], "tris": [(a,b,c)...]}} in character space, and optionally CLIP_PAIRS = [(a, b)].
Exit 0 = every REQUIRED pose clean (stress poses are reported as INFO), 1 = FAIL.
"""
import importlib.util
import json
import math
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
TEMPLATE = os.path.join(HERE, "r15", "r15_block_template.json")
POSES = os.path.join(HERE, "r15", "r15_poses.json")
TOL = 0.03
SPACING = 0.05
SKIN = 0.06  # a piece sample within this distance of its own mount box counts as "on the body skin" (mask below)

# ---- small linear algebra (3-vectors as tuples, 3x3 matrices as 3 row tuples) -------------------------


def vadd(a, b):
    return (a[0] + b[0], a[1] + b[1], a[2] + b[2])


def vsub(a, b):
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def vmul(a, s):
    return (a[0] * s, a[1] * s, a[2] * s)


def vdot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def vcross(a, b):
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def vlen(a):
    return math.sqrt(vdot(a, a))


def mmul(A, B):
    return tuple(tuple(sum(A[i][k] * B[k][j] for k in range(3)) for j in range(3)) for i in range(3))


def mvec(A, v):
    return (vdot(A[0], v), vdot(A[1], v), vdot(A[2], v))


def mT(A):
    return tuple(tuple(A[j][i] for j in range(3)) for i in range(3))


IDENT = ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0))


def rot_xyz(rx, ry, rz):
    """Degrees about Blender X, then Y, then Z (R = Rz·Ry·Rx)."""
    a, b, c = (math.radians(t) for t in (rx, ry, rz))
    Rx = ((1, 0, 0), (0, math.cos(a), -math.sin(a)), (0, math.sin(a), math.cos(a)))
    Ry = ((math.cos(b), 0, math.sin(b)), (0, 1, 0), (-math.sin(b), 0, math.cos(b)))
    Rz = ((math.cos(c), -math.sin(c), 0), (math.sin(c), math.cos(c), 0), (0, 0, 1))
    return mmul(Rz, mmul(Ry, Rx))


class Xf:
    """Rigid transform p -> R·p + t."""

    def __init__(self, R=IDENT, t=(0.0, 0.0, 0.0)):
        self.R, self.t = R, t

    def __call__(self, p):
        return vadd(mvec(self.R, p), self.t)

    def then(self, other):
        """self applied first, then other."""
        return Xf(mmul(other.R, self.R), vadd(mvec(other.R, self.t), other.t))


def about(pivot, R):
    """Rotation R about a point."""
    return Xf(R, vsub(pivot, mvec(R, pivot)))


# ---- template ------------------------------------------------------------------------------------------


def r2b(v):
    """Roblox (X right, Y up, Z back) -> Blender (X right, Y forward, Z up)."""
    return (float(v[0]), -float(v[2]), float(v[1]))


def load_template(path=TEMPLATE):
    raw = json.load(open(path, encoding="utf-8"))
    parts = {}
    for name, p in raw["parts"].items():
        s = p["size"]
        parts[name] = {"c": r2b(p["pos"]), "h": (s[0] / 2, s[2] / 2, s[1] / 2)}
    joints = {}
    for name, j in raw["joints"].items():
        joints[name] = {"parent": j.get("parent"), "child": j["child"], "pivot": r2b(j["pivot"])}  # Root: no parent (JSON null or absent)
    att = {}
    for part, d in raw.get("attachments", {}).items():
        for an, pos in d.items():
            local = r2b(pos)
            att[an] = {"part": part, "local": local, "world": vadd(parts[part]["c"], local)}
    return {"status": raw.get("status", "?"), "parts": parts, "joints": joints, "attachments": att, "raw": raw}


def load_poses(path=POSES):
    return json.load(open(path, encoding="utf-8"))


def joint_order(tpl):
    """Joints with parents first (Root first)."""
    out, done = [], {None}
    pending = dict(tpl["joints"])
    while pending:
        moved = False
        for name, j in list(pending.items()):
            if j["parent"] in done:
                out.append(name)
                done.add(j["child"])
                del pending[name]
                moved = True
        if not moved:
            raise SystemExit(f"r15 template: joint hierarchy broken at {sorted(pending)}")
    return out


def pose_world(tpl, pose):
    """{part: Xf} mapping the rest-pose character space to the posed character space."""
    xf = {}
    for name in joint_order(tpl):
        j = tpl["joints"][name]
        ang = pose.get(name, (0, 0, 0))
        local = about(j["pivot"], rot_xyz(*ang))
        parent = xf[j["parent"]] if j["parent"] else Xf()
        xf[j["child"]] = local.then(parent)
    return xf


def obb(tpl, part, xf):
    p = tpl["parts"][part]
    return {"c": xf(p["c"]), "R": xf.R, "h": p["h"]}


def depth_in_obb(pt, box):
    """> 0: how deep the point is inside the box (distance to the nearest face); <= 0 outside."""
    d = vsub(pt, box["c"])
    local = mvec(mT(box["R"]), d)
    return min(box["h"][i] - abs(local[i]) for i in range(3))


TIGHT = 0.12  # a piece sample this close to its mount part's skin is a tight-fitting layer


def skin_point(pt, box):
    """Nearest point of the box (surface or inside) to pt."""
    local = mvec(mT(box["R"]), vsub(pt, box["c"]))
    cl = tuple(max(-box["h"][i], min(box["h"][i], local[i])) for i in range(3))
    return vadd(box["c"], mvec(box["R"], cl))


def under_body_overlap(pt, mount_box, other_box):
    """A tight layer cannot be cleaner than the bare body. If the sample sits within TIGHT of its mount
    part and the mount's skin right under it is already inside the other part (the bare body self-intersects there — a knee
    folded 120-144 deg in the default run), the contact is the body's, not the piece's."""
    return depth_in_obb(pt, mount_box) > -TIGHT and depth_in_obb(skin_point(pt, mount_box), other_box) > 0


# ---- meshes ----------------------------------------------------------------------------------------------


def samples(verts, tris, spacing=SPACING):
    out = list(verts)
    for a, b, c in tris:
        A, B, C = verts[a], verts[b], verts[c]
        n = max(1, int(math.ceil(max(vlen(vsub(B, A)), vlen(vsub(C, A)), vlen(vsub(C, B))) / spacing)))
        for i in range(n + 1):
            for k in range(n + 1 - i):
                u, v = i / n, k / n
                out.append(vadd(A, vadd(vmul(vsub(B, A), u), vmul(vsub(C, A), v))))
    return out


def winding(pt, verts, tris):
    """Generalized winding number (≈1 inside a closed outward mesh, ≈0 outside)."""
    total = 0.0
    for a, b, c in tris:
        A, B, C = vsub(verts[a], pt), vsub(verts[b], pt), vsub(verts[c], pt)
        la, lb, lc = vlen(A), vlen(B), vlen(C)
        if la < 1e-12 or lb < 1e-12 or lc < 1e-12:
            return 0.5  # on a vertex: treat as boundary (not inside)
        num = vdot(A, vcross(B, C))
        den = la * lb * lc + vdot(A, B) * lc + vdot(B, C) * la + vdot(C, A) * lb
        total += 2 * math.atan2(num, den)
    return total / (4 * math.pi)


def bbox(pts):
    return (tuple(min(p[i] for p in pts) for i in range(3)), tuple(max(p[i] for p in pts) for i in range(3)))


def inside_piece(pt, piece):
    lo, hi = piece["bbox"]
    if any(pt[i] < lo[i] - 1e-9 or pt[i] > hi[i] + 1e-9 for i in range(3)):
        return False
    return winding(pt, piece["verts"], piece["tris"]) > 0.5


# ---- the check ---------------------------------------------------------------------------------------------


def posed_pieces(tpl, pieces, xf):
    out = {}
    for name, pc in pieces.items():
        f = xf[pc["mount"]]
        v = [f(p) for p in pc["verts"]]
        out[name] = {"mount": pc["mount"], "verts": v, "tris": pc["tris"], "bbox": bbox(v)}
    return out


def clip_check(tpl, pieces, poses, names=None, tol=TOL, spacing=SPACING, pairs=(), quiet=False):
    """Returns (ok_required, rows). rows: dicts pose/piece/other/depth/count/hidden/kind."""
    rows = []
    required = set(poses.get("required", []))
    names = names or list(poses["poses"].keys())
    rest_samples = {n: samples(pc["verts"], pc["tris"], spacing) for n, pc in pieces.items()}
    ok_req = True
    all_pieces = pieces
    for pose_name in names:
        pose = poses["poses"][pose_name]
        xf = pose_world(tpl, pose)
        boxes = {p: obb(tpl, p, xf[p]) for p in tpl["parts"]}
        # a piece may list `only_poses` (e.g. a held Tool: in game the toolnone hold animation
        # replaces the arm's walk/run swing, so the hammer is checked in idle / tool_hold / attack poses only)
        pieces = {n: pc for n, pc in all_pieces.items() if not pc.get("only_poses") or pose_name in pc["only_poses"]}
        posed = posed_pieces(tpl, pieces, xf)
        worst = 0.0
        for pname, pc in pieces.items():
            f = xf[pc["mount"]]
            pts = [f(p) for p in rest_samples[pname]]
            plo, phi = bbox(pts)
            for part, box in boxes.items():
                if part == pc["mount"]:
                    continue
                r = vlen(box["h"])  # bounding-sphere prefilter
                if any(box["c"][i] + r < plo[i] or box["c"][i] - r > phi[i] for i in range(3)):
                    continue
                deep = [(depth_in_obb(p, box), p) for p in pts]
                deep = [(d, p) for d, p in deep if d > tol]
                # body-overlap mask: where the other box already pokes into the mount part's own skin the body
                # intersects itself (bent knee, raised thigh); the piece is not worse than the bare body there
                mount_box = boxes[pc["mount"]]
                deep = [(d, p) for d, p in deep if depth_in_obb(p, mount_box) <= -SKIN and not under_body_overlap(p, mount_box, box)]
                if not deep:
                    continue
                visible = [(d, p) for d, p in deep
                           if not any(inside_piece(p, other) for on, other in posed.items() if on != pname)]
                hidden = len(deep) - len(visible)
                if visible:
                    dmax = max(d for d, _ in visible)
                    worst = max(worst, dmax)
                    rows.append({"pose": pose_name, "piece": pname, "other": part, "kind": "body",
                                 "depth": round(dmax, 3), "count": len(visible), "hidden": hidden,
                                 "at": [round(c, 2) for c in max(visible)[1]]})
                elif not quiet:
                    rows.append({"pose": pose_name, "piece": pname, "other": part, "kind": "hidden",
                                 "depth": 0.0, "count": 0, "hidden": hidden, "at": None})
        for a, b in pairs:
            if a not in posed or b not in posed:
                continue
            f = xf[pieces[a]["mount"]]
            pts = [f(p) for p in rest_samples[a]]
            lo, hi = posed[b]["bbox"]
            near = [p for p in pts if all(lo[i] - tol <= p[i] <= hi[i] + tol for i in range(3))]
            bad = [p for p in near if inside_piece(p, posed[b])]
            if bad:
                rows.append({"pose": pose_name, "piece": a, "other": b, "kind": "piece", "depth": None,
                             "count": len(bad), "hidden": 0, "at": [round(c, 2) for c in bad[0]]})
                worst = max(worst, tol * 2)
        clean = worst <= tol and not any(r["pose"] == pose_name and r["kind"] == "piece" for r in rows)
        if pose_name in required and not clean:
            ok_req = False
        if not quiet:
            tag = ("PASS" if clean else "FAIL") if pose_name in required else "INFO"
            bad_rows = [r for r in rows if r["pose"] == pose_name and r["kind"] in ("body", "piece")]
            detail = "; ".join(f"{r['piece']}→{r['other']} " + (f"{r['depth']:.3f} studs ×{r['count']}" if r["depth"] is not None else f"×{r['count']} inside")
                               for r in bad_rows[:6]) or "clean"
            more = f" (+{len(bad_rows) - 6} more)" if len(bad_rows) > 6 else ""
            print(f"{tag}: pose {pose_name}: {detail}{more}", flush=True)
    return ok_req, rows


def max_clear_angle(tpl, pieces, joint, axis, lo=0, hi=120, step=5, base=None, tol=TOL, spacing=0.08):
    """Largest angle (degrees, one axis of one joint) with no visible body clip. Used to size the apron flare."""
    best = None
    a = lo
    while a <= hi:
        pose = dict(base or {})
        ang = [0, 0, 0]
        ang[axis] = a
        pose[joint] = ang
        ok, _ = clip_check(tpl, pieces, {"poses": {"p": pose}, "required": ["p"]}, ["p"], tol, spacing, quiet=True)
        if not ok:
            return best
        best = a
        a += step
    return best


# ---- describe / builder hookup ----------------------------------------------------------------------------


def describe(tpl):
    lo = [min(p["c"][i] - p["h"][i] for p in tpl["parts"].values()) for i in range(3)]
    hi = [max(p["c"][i] + p["h"][i] for p in tpl["parts"].values()) for i in range(3)]
    print(f"R15 template status={tpl['status']}  height {hi[2] - lo[2]:.3f}  width {hi[0] - lo[0]:.3f}  depth {hi[1] - lo[1]:.3f} studs")
    for name, j in tpl["joints"].items():
        print(f"  joint {name:14} {str(j['parent']):12} -> {j['child']:14} pivot {tuple(round(c, 3) for c in j['pivot'])}")
    for an, a in sorted(tpl["attachments"].items()):
        print(f"  attachment {an:24} on {a['part']:14} world {tuple(round(c, 3) for c in a['world'])}")
    return hi[2] - lo[2]


def load_builder(path):
    spec = importlib.util.spec_from_file_location(os.path.splitext(os.path.basename(path))[0], path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def template_sanity(tpl, say):
    """Joint pivots sit on/near both boxes they join; every pose joint name exists."""
    bad = []
    for name, j in tpl["joints"].items():
        for part in filter(None, (j["parent"], j["child"])):
            box = {"c": tpl["parts"][part]["c"], "R": IDENT, "h": tpl["parts"][part]["h"]}
            if depth_in_obb(j["pivot"], box) < -0.12:
                bad.append(f"{name}/{part}")
    say(not bad, f"every joint pivot lies on or inside its two boxes (±0.12){': ' + ','.join(bad) if bad else ''}")
    return not bad


# ---- selftest ----------------------------------------------------------------------------------------------


def box_mesh(lo, hi):
    v = [(x, y, z) for z in (lo[2], hi[2]) for y in (lo[1], hi[1]) for x in (lo[0], hi[0])]
    q = [(0, 2, 3, 1), (4, 5, 7, 6), (0, 1, 5, 4), (2, 6, 7, 3), (0, 4, 6, 2), (1, 3, 7, 5)]
    t = []
    for a, b, c, d in q:
        t += [(a, b, c), (a, c, d)]
    return v, t


def selftest():
    ok = True

    def say(cond, label):
        nonlocal ok
        print(f"{'PASS' if cond else 'FAIL'}: {label}", flush=True)
        ok &= bool(cond)
    tpl = load_template()
    poses = load_poses()
    say(len(tpl["parts"]) == 15 and len(tpl["joints"]) == 15, "template: 15 R15 parts and 15 joints")
    template_sanity(tpl, say)
    unknown = sorted({j for p in poses["poses"].values() for j in p if j not in tpl["joints"]})
    say(not unknown, f"every pose joint exists in the template{': ' + ','.join(unknown) if unknown else ''}")
    say(set(poses["required"]) <= set(poses["poses"]), "required poses exist")
    v, t = box_mesh((-1, -1, -1), (1, 1, 1))
    say(abs(winding((0, 0, 0), v, t) - 1) < 1e-6 and abs(winding((3, 0, 0), v, t)) < 1e-6,
        "winding number: 1 inside a closed box, 0 outside")
    # FK: the posed chain stays connected (wrist pivot maps to the same point via forearm and hand)
    xf = pose_world(tpl, poses["poses"]["run_a"])
    w = tpl["joints"]["LeftWrist"]["pivot"]
    gap = vlen(vsub(xf["LeftLowerArm"](w), xf["LeftHand"](w)))
    say(gap < 1e-9, f"FK keeps the left wrist joined in run_a (gap {gap:.2e})")
    knee = xf["LeftUpperLeg"](tpl["joints"]["LeftKnee"]["pivot"])
    say(knee[1] > 0.4 and knee[2] > tpl["joints"]["LeftKnee"]["pivot"][2] + 0.1,
        f"run_a: +rx at LeftHip swings the knee forward and up ({tuple(round(c, 2) for c in knee)})")
    foot = xf["LeftFoot"](tpl["parts"]["LeftFoot"]["c"])
    say(foot[1] < knee[1], "run_a: a negative knee angle bends the shin back (foot behind the knee)")
    # positive: a chest plate inside the arm planes and a thigh sleeve on its own leg are clean in every pose
    ut, ll = tpl["parts"]["UpperTorso"], tpl["parts"]["LeftUpperLeg"]
    # the boxes are sized from the template (they were hard-coded for the DRAFT rig, and on the
    # measured rig the plate reached the head and the sleeve the torso): plate over the middle 55 % of the chest height,
    # sleeve over the middle 60 % of the thigh.
    uh, lh = 2 * ut["h"][2], 2 * ll["h"][2]
    pv, pt = box_mesh((-0.9, ut["c"][1] + 0.52, ut["c"][2] - 0.275 * uh), (0.9, ut["c"][1] + 0.6, ut["c"][2] + 0.275 * uh))
    sv, st = box_mesh((ll["c"][0] - 0.52, -0.53, ll["c"][2] - 0.3 * lh), (ll["c"][0] + 0.48, 0.53, ll["c"][2] + 0.3 * lh))
    good = {"Plate": {"mount": "UpperTorso", "verts": pv, "tris": pt}, "Sleeve": {"mount": "LeftUpperLeg", "verts": sv, "tris": st}}
    g_ok, _ = clip_check(tpl, good, {"poses": poses["poses"], "required": ["idle", "walk_a", "run_a", "run_b"]},
                         ["idle", "walk_a", "run_a", "run_b"], quiet=True)
    say(g_ok, "chest plate (|x| ≤ 0.9) + left thigh sleeve: clean in idle, walk and run")
    # NEGATIVE 1: a belt that wraps the torso 1.2 wide reaches into the hanging arms in idle
    wv, wt = box_mesh((-1.2, -0.6, 3.2), (1.2, 0.6, 3.6))
    n_ok, rows = clip_check(tpl, {"Belt": {"mount": "UpperTorso", "verts": wv, "tris": wt}}, poses, ["idle"], quiet=True)
    hit = sorted({r["other"] for r in rows if r["kind"] == "body"})
    say(not n_ok and "LeftUpperArm" in hit and "RightLowerArm" in hit, f"NEGATIVE: a 2.4-wide belt clips the hanging arms in idle ({','.join(hit)})")
    # NEGATIVE 2: an unflared apron panel on the LowerTorso is hit by the forward thigh in run_a
    lt = tpl["parts"]["LowerTorso"]
    av, at = box_mesh((-0.7, lt["c"][1] + 0.55, 1.8), (0.7, lt["c"][1] + 0.62, 3.1))
    a_ok, rows = clip_check(tpl, {"Panel": {"mount": "LowerTorso", "verts": av, "tris": at}}, poses, ["idle", "run_a"], quiet=True)
    idle_hits = [r for r in rows if r["pose"] == "idle" and r["kind"] == "body"]
    run_hits = sorted({r["other"] for r in rows if r["pose"] == "run_a" and r["kind"] == "body"})
    say(not idle_hits and "LeftUpperLeg" in run_hits,
        f"NEGATIVE: a straight apron panel is clean in idle, clipped by the thigh in run_a ({','.join(run_hits)})")
    # hidden rule: the same thigh contact counts as hidden when another closed piece of the outfit covers it
    cv, ct = box_mesh((-2.5, -2.5, 0.0), (2.5, 2.5, 6.5))
    h_ok, rows = clip_check(tpl, {"Panel": {"mount": "LowerTorso", "verts": av, "tris": at},
                                  "Cover": {"mount": "LowerTorso", "verts": cv, "tris": ct}}, poses, ["run_a"], quiet=True)
    say(h_ok and not [r for r in rows if r["kind"] == "body"], "hidden rule: a contact inside another closed piece is not a visible clip")
    # max clear angle for the straight panel: somewhere between 0 and 45 degrees of hip flexion
    ang = max_clear_angle(tpl, {"Panel": {"mount": "LowerTorso", "verts": av, "tris": at}}, "LeftHip", 0, 0, 90, 5)
    say(ang is not None and 0 <= ang < 45, f"straight panel stays clear up to {ang}° hip flexion (< 45°)")
    print(f"R15_FIT SELFTEST {'PASS' if ok else 'FAIL'}", flush=True)
    return ok


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # Windows console is cp1252
    a = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else sys.argv[1:]

    def opt(n, d=None):
        return a[a.index(n) + 1] if n in a else d
    if "--selftest" in a:
        return 0 if selftest() else 1
    tpl = load_template(opt("--template", TEMPLATE))
    if "--describe" in a:
        describe(tpl)
        return 0
    if opt("--check"):
        mod = load_builder(opt("--check"))
        poses = load_poses(opt("--poses-file", POSES))
        variant = opt("--variant", getattr(mod, "DEFAULT_VARIANT", None))
        pieces = mod.clip_pieces(tpl, variant)
        names = opt("--poses").split(",") if opt("--poses") else poses["required"] + poses.get("stress", [])
        print(f"R15_FIT template={tpl['status']} poses={','.join(names)} tol={float(opt('--tol', TOL))} pieces={','.join(pieces)}"
              + (f" variant={variant}" if variant else ""), flush=True)
        ok, rows = clip_check(tpl, pieces, poses, names, float(opt("--tol", TOL)), float(opt("--spacing", SPACING)),
                              getattr(mod, "CLIP_PAIRS", ()))
        if opt("--json"):
            os.makedirs(os.path.dirname(os.path.abspath(opt("--json"))), exist_ok=True)
            with open(opt("--json"), "w", encoding="utf-8", newline="\n") as fh:
                json.dump({"template": tpl["status"], "variant": variant, "ok": ok, "rows": rows}, fh, indent=1)
        print(f"R15_FIT {'PASS' if ok else 'FAIL'}: required poses {'clean' if ok else 'clip'} (template {tpl['status']})", flush=True)
        return 0 if ok else 1
    raise SystemExit("need --check <builder.py> | --describe | --selftest")


if __name__ == "__main__":
    sys.exit(main())
