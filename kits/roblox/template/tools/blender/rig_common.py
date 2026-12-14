"""rig_common.py — shared engine for the game's rig-family TEST RIGS.

Each `tools/blender/build_rig_<family>.py` describes ONE rig family as plain data + small motion functions:
  FAMILY      id (e.g. "R1"), title, route (library skeleton the plan adopts, or CUSTOM)
  skeleton(p) -> {bone: (parent, head, tail, proxy radius)} at the proportions `p` (PB4 §6 names)
  TEMPLATES   proportion templates {name: params} (e.g. small 0.3× / large 0.6×); `height` = top of the body
  clips(p)    -> {clip: {"frames", "loop", "markers", "keys": {bone: [(frame, (rx, ry, rz), (tx, ty, tz))]}}}
  CONTRACT    telegraph timing rows (server kind -> clip; the game's animation contract)
  SPECIES     species -> (template, server kind) for the speed-band report
This module turns that into: numbers + checks without Blender (`--plan`, `--selftest`), the JSON contract
`tools/blender/rigs/rig_families.json` (`--emit-json`, `--check-json`; read by tests/lune/specs/RigFamilies.spec.luau),
a library-adoption check (`--check-adopt <rig_report.json> [--map rename.json]`, a library rig report), and in
Blender: an armature + a grey proxy mesh skinned 100 % per bone + ONE Action per clip (30 fps, in place, linear keys,
`Impact`/`Footstep`/… as pose markers), saved as a .blend and exported ONE FBX PER CLIP (PB4 §6) with the calibrated
settings file (`tools/blender/fbx_settings.json`; refused while it is not calibrated).

Rotation convention: a key's (rx, ry, rz) degrees turn the bone about the
world X, Y, Z axes of the REST pose, around the bone's head joint, applied X then Y then Z; children inherit. +X =
the creature's right, +Y = forward (front), Z = up; +rx pitches the bone's far end forward/up (y→z). Translations
(tx, ty, tz) move the bone's head in the rest frame (retract, hop, burrow). In Blender each key is converted to the
pose-bone basis with Lr^T R Lr (Lr = the bone's rest matrix), so the pure-Python FK here and Blender agree.
Exit 0 = PASS, 1 = FAIL, 3 = export skipped (no calibrated FBX settings yet).
"""

import json
import math
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))
FPS = 30
R15 = 5.2
JSON_PATH = os.path.join(HERE, "rigs", "rig_families.json")
# every tools/blender/build_rig_<family>.py the game has (the game writes its own family builders)
FAMILY_MODULES = tuple(sorted(n[:-3] for n in os.listdir(HERE) if n.startswith("build_rig_") and n.endswith(".py")))
CORE = ("Root", "Pelvis", "Spine1", "Head")  # every family (PB4 §6); Neck except where noted by the family
BASE_CLIPS = ("Idle", "Walk", "Hop", "Fly", "Run", "Telegraph", "Attack", "Hit", "Pop")  # the clip names the game plays
EXTENDED_CLIPS = BASE_CLIPS + ("Glide", "Perch", "Burrowed", "PopUp", "Enrage", "Phase2", "Phase3")
CLIP_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")  # gen_assetids.py MODEL_CLIP_RE
BONE_RE = re.compile(r"^[A-Z][A-Za-z]*\d?(_[LR])?(_\d)?$")
SPEED_CLAMP = (0.6, 1.6)  # playback speed = measured / authored, clamped
TELEGRAPH_RANGE = (0.5, 2.0)  # derived telegraph playback speed must lie here
SPEED_CLASSES = {"VerySlow": 8, "Slow": 12, "Medium": 16, "Fast": 22, "VeryFast": 28}  # keep equal to the game's speed classes (studs/s)

# ---- vectors / rotations ----------------------------------------------------------------------------------


def add(a, b):
    return (a[0] + b[0], a[1] + b[1], a[2] + b[2])


def sub(a, b):
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def mul(a, s):
    return (a[0] * s, a[1] * s, a[2] * s)


def dot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def cross(a, b):
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def norm(a):
    ln = math.sqrt(dot(a, a)) or 1.0
    return (a[0] / ln, a[1] / ln, a[2] / ln)


def mat_vec(m, v):
    return (dot(m[0], v), dot(m[1], v), dot(m[2], v))


def mat_mul(a, b):
    cols = [(b[0][j], b[1][j], b[2][j]) for j in range(3)]
    return tuple(tuple(dot(a[i], cols[j]) for j in range(3)) for i in range(3))


def transpose(m):
    return tuple(tuple(m[j][i] for j in range(3)) for i in range(3))


IDENT = ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0))


def rot_axis(axis, deg):
    x, y, z = axis
    c, s = math.cos(math.radians(deg)), math.sin(math.radians(deg))
    C = 1 - c
    return (
        (c + x * x * C, x * y * C - z * s, x * z * C + y * s),
        (y * x * C + z * s, c + y * y * C, y * z * C - x * s),
        (z * x * C - y * s, z * y * C + x * s, c + z * z * C),
    )


def euler(r):
    """(rx, ry, rz) degrees about world X then Y then Z -> 3x3. A list [(axis, deg), ...] is applied in that order
    instead (a POSES form, so a family can reuse exact angles from another builder)."""
    if isinstance(r, list):
        R = IDENT
        for axis, deg in r:
            R = mat_mul(rot_axis(axis, deg), R)
        return R
    return mat_mul(rot_axis((0, 0, 1), r[2]), mat_mul(rot_axis((0, 1, 0), r[1]), rot_axis((1, 0, 0), r[0])))


def _lerp_rot(r0, r1, u):
    if isinstance(r0, list):
        return [(a0, d0 + (d1 - d0) * u) for (a0, d0), (_a1, d1) in zip(r0, r1)]
    return tuple(a + (b - a) * u for a, b in zip(r0, r1))


def mat_to_quat(m):
    tr = m[0][0] + m[1][1] + m[2][2]
    if tr > 0:
        s = math.sqrt(tr + 1.0) * 2
        return (0.25 * s, (m[2][1] - m[1][2]) / s, (m[0][2] - m[2][0]) / s, (m[1][0] - m[0][1]) / s)
    if m[0][0] > m[1][1] and m[0][0] > m[2][2]:
        s = math.sqrt(1.0 + m[0][0] - m[1][1] - m[2][2]) * 2
        return ((m[2][1] - m[1][2]) / s, 0.25 * s, (m[0][1] + m[1][0]) / s, (m[0][2] + m[2][0]) / s)
    if m[1][1] > m[2][2]:
        s = math.sqrt(1.0 + m[1][1] - m[0][0] - m[2][2]) * 2
        return ((m[0][2] - m[2][0]) / s, (m[0][1] + m[1][0]) / s, 0.25 * s, (m[1][2] + m[2][1]) / s)
    s = math.sqrt(1.0 + m[2][2] - m[0][0] - m[1][1]) * 2
    return ((m[1][0] - m[0][1]) / s, (m[0][2] + m[2][0]) / s, (m[1][2] + m[2][1]) / s, 0.25 * s)


# ---- skeleton helpers -------------------------------------------------------------------------------------


def order(bones):
    out, left = [], dict(bones)
    while left:
        progressed = False
        for b, spec in list(left.items()):
            if spec[0] is None or spec[0] in out:
                out.append(b)
                del left[b]
                progressed = True
        if not progressed:
            raise SystemExit(f"skeleton has a loop or a missing parent: {sorted(left)}")
    return out


def chain(bones, names, parent, points, radii):
    """Add a bone chain: names[i] goes from points[i] to points[i+1]; the first bone's parent is `parent`."""
    for i, n in enumerate(names):
        bones[n] = (parent if i == 0 else names[i - 1], points[i], points[i + 1], radii[i])


def mirror(bones, side_from="_R", side_to="_L"):
    """Copy every `*_R*` bone to `*_L*` with X negated (the creature's right is +X, PB4 §7)."""
    for n, (par, h, t, r) in list(bones.items()):
        if side_from in n:
            m = n.replace(side_from, side_to)
            mp = par.replace(side_from, side_to) if par else par
            bones[m] = (mp, (-h[0], h[1], h[2]), (-t[0], t[1], t[2]), r)


def scaled(bones, s):
    return {n: (p, mul(h, s), mul(t, s), r * s) for n, (p, h, t, r) in bones.items()}


# ---- forward kinematics ---------------------------------------------------------------------------------


def key_at(keys, f):
    """Linear interpolation of [(frame, rot3, tr3)] at frame f -> (rot3, tr3)."""
    if not keys:
        return (0.0, 0.0, 0.0), (0.0, 0.0, 0.0)
    if f <= keys[0][0]:
        return keys[0][1], keys[0][2]
    for (f0, r0, t0), (f1, r1, t1) in zip(keys, keys[1:]):
        if f0 <= f <= f1:
            u = 0.0 if f1 == f0 else (f - f0) / (f1 - f0)
            return (_lerp_rot(r0, r1, u), tuple(a + (b - a) * u for a, b in zip(t0, t1)))
    return keys[-1][1], keys[-1][2]


def pose(bones, keys, f):
    """{bone: (A, t)} with posed p = A p_rest + t (rest frame -> posed frame)."""
    out = {}
    for b in order(bones):
        parent, head = bones[b][0], bones[b][1]
        rot, tr = key_at(keys.get(b, []), f)
        R = euler(rot)
        if parent is None:
            out[b] = (R, add(sub(head, mat_vec(R, head)), tr))
            continue
        Ap, tp = out[parent]
        out[b] = (mat_mul(Ap, R), add(mat_vec(Ap, add(sub(head, mat_vec(R, head)), tr)), tp))
    return out


def posed_point(xf, bone, p):
    A, t = xf[bone]
    return add(mat_vec(A, p), t)


# ---- proxy mesh (grey, one octagonal prism per deform bone, 100 % weighted) ------------------------------


def proxy(bones, sides=6):
    """Returns (verts, faces, weights {bone: [vertex ids]}) — closed prisms; Root has none."""
    verts, faces, groups = [], [], {}
    for b, (parent, h, t, r) in bones.items():
        if parent is None or r <= 0:
            continue
        d = sub(t, h)
        ln = math.sqrt(dot(d, d))
        if ln < 1e-6:
            continue
        ax = norm(d)
        ref = (0, 0, 1) if abs(ax[2]) < 0.9 else (1, 0, 0)
        u = norm(cross(ax, ref))
        v = cross(ax, u)
        base = len(verts)
        for end in (h, t):
            for k in range(sides):
                a = 2 * math.pi * k / sides
                verts.append(add(end, add(mul(u, r * math.cos(a)), mul(v, r * math.sin(a)))))
        c0, c1 = len(verts), len(verts) + 1
        verts += [sub(h, mul(ax, r * 0.5)), add(t, mul(ax, r * 0.5))]
        for k in range(sides):
            k1 = (k + 1) % sides
            faces.append((base + k, base + k1, base + sides + k1))
            faces.append((base + k, base + sides + k1, base + sides + k))
            faces.append((base + k1, base + k, c0))
            faces.append((base + sides + k, base + sides + k1, c1))
        groups[b] = list(range(base, len(verts)))
    return verts, faces, groups


# ---- the family object ------------------------------------------------------------------------------------


class Family:
    def __init__(self, mod):
        self.mod = mod
        self.id = mod.FAMILY["id"]
        self.meta = mod.FAMILY
        self.templates = mod.TEMPLATES

    def bones(self, template):
        p = dict(self.templates[template])
        raw = self.mod.skeleton(p)
        if p.get("span"):  # winged families size by wingspan (X extent of the rest T-pose)
            xs = [c[0] for _, h, t, _ in raw.values() for c in (h, t)]
            return scaled(raw, p["span"] / (max(xs) - min(xs)))
        if p.get("length"):  # flat / long families (crawler, shell) size by nose-to-tail length
            ys = [c[1] for _, h, t, _ in raw.values() for c in (h, t)]
            return scaled(raw, p["length"] / (max(ys) - min(ys)))
        top = max(max(h[2], t[2]) for _, h, t, _ in raw.values())
        return scaled(raw, p["height"] / top) if p.get("height") else raw

    def clips(self, template=None):
        """Clips are authored once per family on the base template; translations use the FINAL (scaled) studs:
        p["_pelvis_z"] = the pelvis height and p["_scale"] = final / raw skeleton scale."""
        tname = template or self.meta["base_template"]
        p = dict(self.templates[tname])
        raw = self.mod.skeleton(dict(p))
        b = self.bones(tname)
        p["_pelvis_z"] = b["Pelvis"][1][2]
        p["_scale"] = math.dist(b["Pelvis"][1], b["Pelvis"][2]) / (math.dist(raw["Pelvis"][1], raw["Pelvis"][2]) or 1)
        return self.mod.clips(p)

    def feet(self):
        return self.meta.get("feet", ())


def stride_speed(leg_len, swing_deg, frames, duty=0.5):
    """In-place gait: the planted foot sweeps 2 L sin(A) during the stance part (duty) of the cycle."""
    return 2 * leg_len * math.sin(math.radians(swing_deg)) / (duty * frames / FPS)


def leg_length(bones, names):
    return sum(math.dist(bones[n][1], bones[n][2]) for n in names)


def family_json(fam):
    """The JSON contract block of one family (clips with frames/loop/markers, templates, contract, species)."""
    base = fam.meta["base_template"]
    clips = fam.clips(base)
    tpls = {}
    for name, p in fam.templates.items():
        b = fam.bones(name)
        legs = fam.meta.get("leg_chain")
        tpls[name] = {
            "height": round(max(max(h[2], t[2]) for _, h, t, _ in b.values()), 3),
            "length": round(
                max(c[1] for _, h, t, _ in b.values() for c in (h, t))
                - min(c[1] for _, h, t, _ in b.values() for c in (h, t)),
                3,
            ),
            "scale_note": p.get("note", ""),
            "pelvis_z": round(b["Pelvis"][1][2], 4),
            "leg_len": round(leg_length(b, legs), 3) if legs else None,
        }
    out_clips = {}
    for n, c in clips.items():
        rec = {"frames": c["frames"], "loop": c["loop"], "markers": c.get("markers", {})}
        for k in ("swing_deg", "duty", "alias_of", "note", "hop_len",
                  "authored_sps", "authored_frames", "authored_src"):
            if k in c:
                rec[k] = c[k]
        out_clips[n] = rec
    names = sorted(fam.bones(base))
    return {
        "sprint": fam.meta["sprint"],
        "title": fam.meta["title"],
        "route": fam.meta["route"],
        "base_template": base,
        "bones": names,
        "bone_count": len(names),
        "aliases": fam.meta.get("aliases", {}),
        "locomotion": fam.meta.get("locomotion", {}),
        "templates": tpls,
        "clips": out_clips,
        "contract": fam.mod.CONTRACT,
        "species": fam.mod.SPECIES,
        "speed_exceptions": fam.meta.get("speed_exceptions", {}),
    }


def load_families():
    sys.path.insert(0, HERE)
    import importlib

    return [Family(importlib.import_module(m)) for m in FAMILY_MODULES]


def emit_json(path=JSON_PATH, check=False):
    data = {
        "_what": "GENERATED by `python tools/blender/rig_common.py --emit-json` from the "
        "tools/blender/build_rig_*.py modules. Do not edit by hand: "
        "change the family module and re-emit; `--check-json` and tests/lune/specs/RigFamilies.spec.luau "
        "fail on drift. fps 30; frames are the clip length (0 … frames); markers in frames; contract "
        "rows: mode lead = speed = impact/30/server_s, pattern = "
        "no timed tell (Telegraph = nil), no-lead = the server resolves at once (start the "
        "clip at Impact - 1 frame), pending = the kind has no config yet.",
        "fps": FPS,
        "speed_clamp": list(SPEED_CLAMP),
        "telegraph_range": list(TELEGRAPH_RANGE),
        "families": {f.id: family_json(f) for f in load_families()},
    }
    text = json.dumps(data, indent=1, sort_keys=True) + "\n"
    if check:
        old = open(path, encoding="utf-8").read() if os.path.exists(path) else ""
        ok = old == text
        print(
            f"RIG_JSON {'PASS' if ok else 'FAIL'}: {path} {'matches the modules' if ok else 'is stale: re-emit'}",
            flush=True,
        )
        return ok
    os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path, "w", encoding="utf-8", newline="\n").write(text)
    print(f"RIG_JSON written: {path} ({len(data['families'])} families)", flush=True)
    return True


# ---- checks (no Blender) ----------------------------------------------------------------------------------


def check_family(fam, say):
    """Every pure check for one family. say(cond, label) reports."""
    meta = fam.meta
    for tname in fam.templates:
        b = fam.bones(tname)
        names = set(b)
        say(
            b["Root"][0] is None and max(abs(c) for c in b["Root"][1]) < 1e-9,
            f"{fam.id}/{tname}: Root at the origin, no parent (Roblox root bone, no influence)",
        )
        core = set(CORE) | set(meta.get("core_extra", ()))
        say(core <= names, f"{fam.id}/{tname}: PB4 §6 core bones present ({len(names)} bones)")
        bad = [n for n in names if not BONE_RE.match(n)]
        say(not bad, f"{fam.id}/{tname}: PB4 bone-name pattern{': ' + ','.join(bad) if bad else ''}")
        lone = [n for n in names if "_R" in n and n.replace("_R", "_L") not in names]
        sym = [
            n
            for n in names
            if "_R" in n
            and n.replace("_R", "_L") in names
            and math.dist(b[n][1], (-b[n.replace("_R", "_L")][1][0],) + b[n.replace("_R", "_L")][1][1:]) > 1e-6
        ]
        say(not lone and not sym, f"{fam.id}/{tname}: every _R bone has a mirrored _L twin")
        feet = [b[n][2] for n in fam.feet()]
        if feet and not meta.get("no_ground"):
            say(
                all(abs(p[2]) < 0.02 * max(1.0, b["Pelvis"][1][2]) for p in feet),
                f"{fam.id}/{tname}: foot tips on the ground at rest ({', '.join(f'{p[2]:.3f}' for p in feet)})",
            )
        v, f, g = proxy(b)
        say(len(f) <= meta.get("proxy_tris", 1500), f"{fam.id}/{tname}: grey proxy {len(f)} tris")
    clips = fam.clips()
    b = fam.bones(fam.meta["base_template"])
    need = set(meta["required_clips"])
    missing = sorted(need - set(clips))
    say(
        not missing,
        f"{fam.id}: family clips present ({len(need)}){': missing ' + ', '.join(missing) if missing else ''}",
    )
    for n, c in clips.items():
        frames = c["frames"]
        good = CLIP_RE.match(n) and isinstance(frames, int) and frames > 0
        keys = c["keys"]
        unknown = [k for k in keys if k not in b]
        out = [k for k, ks in keys.items() for (fr, _r, _t) in ks if not 0 <= fr <= frames]
        unsorted = [k for k, ks in keys.items() if [x[0] for x in ks] != sorted(x[0] for x in ks)]
        say(
            good and not unknown and not out and not unsorted,
            f"{fam.id} {n}: {frames} f, keys on {len(keys)} bones in range"
            + (" unknown " + ",".join(unknown) if unknown else ""),
        )
        if c["loop"]:
            badloop = [
                k for k, ks in keys.items() if ks and (ks[0][0] != 0 or ks[-1][0] != frames or ks[0][1:] != ks[-1][1:])
            ]
            say(
                not badloop,
                f"{fam.id} {n}: loops (every animated bone keyed at 0 and {frames}, equal)"
                f"{': ' + ','.join(badloop) if badloop else ''}",
            )
        for m, fr in c.get("markers", {}).items():
            frs = fr if isinstance(fr, list) else [fr]
            say(all(0 <= x <= frames for x in frs), f"{fam.id} {n}: marker {m} {fr} inside 0..{frames}")
        if fam.feet() and not meta.get("no_ground") and n not in meta.get("airborne_clips", ()):
            low = min(
                posed_point(pose(b, keys, fr), foot_bone, b[foot_bone][2])[2]
                for fr in sample_frames(c)
                for foot_bone in fam.feet()
            )
            say(low >= -0.03 * max(1.0, b["Pelvis"][1][2]), f"{fam.id} {n}: feet stay above ground (lowest {low:.3f})")
    probs = contract_problems(clips, fam.mod.CONTRACT)
    say(
        not probs,
        f"{fam.id}: telegraph contract ({len(fam.mod.CONTRACT)} rows){': ' + '; '.join(probs) if probs else ''}",
    )
    for row in fam.mod.CONTRACT:
        imp = clips.get(row["clip"], {}).get("markers", {}).get("Impact")
        if row["mode"] == "lead" and isinstance(imp, int) and row.get("server_s"):
            print(
                f"INFO: {fam.id} contract {row['kind']}: {imp} f to Impact / {row['server_s']} s -> speed "
                f"{imp / FPS / row['server_s']:.3f}",
                flush=True,
            )
    for name in meta.get("aliases", {}).values():
        say(name in clips, f"{fam.id}: alias target {name} exists")
    if hasattr(fam.mod, "extra_checks"):
        fam.mod.extra_checks(fam, say)


def contract_problems(clips, rows):
    """Problems of a telegraph contract against a clip set (empty = good)."""
    out = []
    for row in rows:
        clip = clips.get(row["clip"])
        if clip is None:
            out.append(f"{row['kind']}: no clip {row['clip']}")
            continue
        if row["mode"] not in ("lead", "pattern", "no-lead", "pending"):
            out.append(f"{row['kind']}: unknown mode {row['mode']}")
        imp = clip.get("markers", {}).get("Impact")
        if row["mode"] in ("lead", "no-lead") and not isinstance(imp, int):
            out.append(f"{row['kind']}: {row['clip']} has no Impact marker")
        if row["mode"] == "lead":
            if not row.get("server_s"):
                out.append(f"{row['kind']}: lead row without server seconds")
            elif isinstance(imp, int):
                sp = imp / FPS / row["server_s"]
                if not TELEGRAPH_RANGE[0] <= sp <= TELEGRAPH_RANGE[1]:
                    out.append(f"{row['kind']}: speed {sp:.2f} outside {TELEGRAPH_RANGE}")
        if row["mode"] == "pattern" and row.get("server_s") is not None:
            out.append(f"{row['kind']}: pattern row with server seconds")
    return out


def sample_frames(c):
    fr = sorted({k[0] for ks in c["keys"].values() for k in ks} | {0, c["frames"]})
    mids = [(a + b) / 2 for a, b in zip(fr, fr[1:])]
    return sorted(set(fr) | set(mids))


def speed_report(fam):
    """[(species, template, clip, server sps, authored sps, factor, ok)] for ground/air locomotion."""
    rows = []
    clips = fam.clips()
    loc = fam.meta.get("locomotion", {})
    for sp, (tname, kind, speed_word) in fam.mod.SPECIES.items():
        if speed_word is None:
            continue
        sps = SPEED_CLASSES[speed_word]
        clip = loc.get("slow") if sps < SPEED_CLASSES["Medium"] else loc.get("fast")
        c = clips.get(clip) if clip else None
        if not c or "swing_deg" not in c and "hop_len" not in c and "authored_sps" not in c:
            continue
        b = fam.bones(tname)
        legs = fam.meta.get("leg_chain")
        if "authored_sps" in c and legs:  # measured on an adopted library clip, base template
            base_b = fam.bones(fam.meta["base_template"])
            authored = (c["authored_sps"] * leg_length(b, legs) / leg_length(base_b, legs)
                        * c.get("authored_frames", c["frames"]) / c["frames"])  # a longer cycle plants slower
        elif "hop_len" in c:
            authored = (
                c["hop_len"]
                * (b["Pelvis"][1][2] / fam.bones(fam.meta["base_template"])["Pelvis"][1][2])
                / (c["frames"] / FPS)
            )
        else:
            authored = stride_speed(
                leg_length(b, fam.meta["leg_chain"]), c["swing_deg"], c["frames"], c.get("duty", 0.5)
            )
        factor = sps / authored
        rows.append(
            (sp, tname, clip, sps, round(authored, 2), round(factor, 2), SPEED_CLAMP[0] <= factor <= SPEED_CLAMP[1])
        )
    return rows


def adopt_check(fam, report_path, map_path=None, template=None):
    """Compare a library armature (a rig report JSON) with this family template: after the rename map
    (library name -> family name), every family bone that the template DEFORMS must exist with the same parent.
    Returns (verdict, details)."""
    rep = json.load(open(report_path, encoding="utf-8"))
    arm = rep[0] if isinstance(rep, list) else rep
    ren = json.load(open(map_path, encoding="utf-8")) if map_path else {}
    lib = {}
    for bone in arm["bones"]:
        n = ren.get(bone["name"], bone["name"])
        lib[n] = ren.get(bone["parent"], bone["parent"]) if bone["parent"] else None
    fam_b = fam.bones(template or fam.meta["base_template"])
    required = [n for n in fam_b if n not in fam.meta.get("optional_bones", ())]
    missing = [n for n in required if n not in lib]
    wrong = [n for n in required if n in lib and n != "Root" and lib[n] != fam_b[n][0]]
    extra = sorted(set(lib) - set(fam_b))
    verdict = (
        "ADOPTABLE"
        if not missing and not wrong
        else ("ADOPTABLE WITH ADDITIONS" if not wrong and len(missing) <= 4 else "NOT ADOPTABLE")
    )
    return verdict, {"missing": missing, "wrong_parent": wrong, "extra": extra}


# ---- Blender (bpy) ----------------------------------------------------------------------------------------


def _fcurves(action):
    if hasattr(action, "fcurves") and len(getattr(action, "layers", [])) == 0:
        return list(action.fcurves)
    out = []
    for layer in getattr(action, "layers", []):
        for strip in layer.strips:
            for bag in getattr(strip, "channelbags", []):
                out.extend(bag.fcurves)
    if not out and hasattr(action, "fcurves"):
        out = list(action.fcurves)
    return out


def to_blender(fam, template, clips=None):
    """Armature `<id>_<template>` + mesh `<id>_<template>_Proxy` (100 % per-bone groups, Armature modifier) + one
    Action per clip. Idempotent for the objects it creates; the factory Cube/Camera/Light of an unsaved scene go."""
    import bpy
    from mathutils import Matrix, Quaternion, Vector

    name = f"{fam.id}_{template}"
    for o in list(bpy.data.objects):
        if o.name.startswith(name) or (not bpy.data.filepath and o.name in ("Cube", "Camera", "Light")):
            bpy.data.objects.remove(o, do_unlink=True)
    bones = fam.bones(template)
    ad = bpy.data.armatures.new(name)
    arm = bpy.data.objects.new(name, ad)
    bpy.context.scene.collection.objects.link(arm)
    bpy.context.view_layer.objects.active = arm
    arm.select_set(True)
    bpy.ops.object.mode_set(mode="EDIT")
    for b in order(bones):
        parent, h, t, _r = bones[b]
        eb = ad.edit_bones.new(b)
        eb.head, eb.tail, eb.roll = h, t if math.dist(h, t) > 1e-4 else add(h, (0, 0, 0.1)), 0.0
        eb.use_deform = parent is not None
        if parent:
            eb.parent = ad.edit_bones[parent]
            eb.use_connect = False
    bpy.ops.object.mode_set(mode="OBJECT")
    verts, faces, groups = proxy(bones)
    me = bpy.data.meshes.new(f"{name}_Proxy")
    me.from_pydata(verts, [], faces)
    me.validate(clean_customdata=False)
    me.update()
    for poly in me.polygons:
        poly.use_smooth = False
    px = bpy.data.objects.new(f"{name}_Proxy", me)
    bpy.context.scene.collection.objects.link(px)
    mat = bpy.data.materials.get("RigProxyGrey") or bpy.data.materials.new("RigProxyGrey")
    mat.diffuse_color = (0.55, 0.55, 0.55, 1.0)
    px.data.materials.append(mat)
    for b, ids in groups.items():
        px.vertex_groups.new(name=b).add(ids, 1.0, "REPLACE")
    px.parent = arm
    px.modifiers.new("Armature", "ARMATURE").object = arm
    clips = clips or fam.clips(template)
    rest = {pb.name: Matrix(pb.bone.matrix_local.to_3x3()) for pb in arm.pose.bones}
    arm.animation_data_create()
    made = {}
    for cname, c in clips.items():
        act = bpy.data.actions.new(cname)
        act.use_fake_user = True
        arm.animation_data.action = act
        for pb in arm.pose.bones:
            pb.rotation_mode = "QUATERNION"
            pb.rotation_quaternion = (1, 0, 0, 0)
            pb.location = (0, 0, 0)
        # every bone is keyed in every clip (unkeyed bones would keep the last clip's values and bake into this
        # one): bones the clip does not animate get identity keys at 0 and at the end
        full = dict(c["keys"])
        for bn in bones:
            if bn not in full:
                full[bn] = [(0, (0.0, 0.0, 0.0), (0.0, 0.0, 0.0)), (c["frames"], (0.0, 0.0, 0.0), (0.0, 0.0, 0.0))]
        for b, ks in full.items():
            pb = arm.pose.bones[b]
            Lr = rest[b]
            for fr, rot, tr in ks:  # location is keyed too (zeros included) so no clip inherits another's offset
                R = Matrix(euler(rot))
                basis = Lr.transposed() @ R @ Lr
                pb.rotation_quaternion = basis.to_quaternion()
                pb.keyframe_insert("rotation_quaternion", frame=fr)
                pb.location = Lr.transposed() @ Vector(tr)
                pb.keyframe_insert("location", frame=fr)
        for fc in _fcurves(act):
            for kp in fc.keyframe_points:
                kp.interpolation = "LINEAR"
        act.use_frame_range = True
        act.frame_start, act.frame_end = 0, c["frames"]
        act["loop"] = bool(c["loop"])
        for m, fr in c.get("markers", {}).items():
            for x in fr if isinstance(fr, list) else [fr]:
                pm = act.pose_markers.new(m)
                pm.frame = int(x)
        made[cname] = act
    first = fam.meta["required_clips"][0]
    arm.animation_data.action = made.get(first) or next(iter(made.values()))
    _ = Quaternion  # noqa: F841 (imported for clarity of the basis maths)
    return arm, px, made


def posed_tip_blender(arm, bone, frame):
    """World position of a bone's tail at a frame (Blender's own evaluation) — used to cross-check the FK."""
    import bpy

    bpy.context.scene.frame_set(frame)
    pb = arm.pose.bones[bone]
    return tuple(arm.matrix_world @ pb.tail)


def blender_selftest(fam, say_bl):
    """bpy half: build the base template, compare Blender's pose with the pure FK on 3 clips, save, export 2 clips
    with a TEMPORARY settings file (the real one is the calibrated fbx_settings.json), re-import and compare bone names + action count."""
    import tempfile

    import bpy

    sys.path.insert(0, HERE)
    import _bl
    import export_fbx

    ok = True
    tmp = tempfile.mkdtemp(prefix=f"rig_{fam.id}_")
    _bl.reset()
    tpl = fam.meta["base_template"]
    arm, px, acts = to_blender(fam, tpl)
    to_blender(fam, tpl)  # idempotent
    arm = bpy.data.objects[f"{fam.id}_{tpl}"]
    names = sorted(o.name for o in bpy.data.objects)
    ok &= say_bl(
        names == sorted([f"{fam.id}_{tpl}", f"{fam.id}_{tpl}_Proxy"]),
        "selftest objects after two runs",
        ",".join(names),
    )
    clips = fam.clips(tpl)
    ok &= say_bl(
        set(clips) <= {a.name for a in bpy.data.actions}, "selftest one Action per clip", f"{len(clips)} clips"
    )
    bones = fam.bones(tpl)
    worst = 0.0
    probe = [c for c in fam.meta["required_clips"] if c in clips][:3]
    tips = [b for b in fam.meta.get("probe_bones", ()) if b in bones]
    for cname in probe:
        arm.animation_data.action = bpy.data.actions[cname]
        c = clips[cname]
        for fr in sorted({k[0] for ks in c["keys"].values() for k in ks})[:6]:
            xf = pose(bones, c["keys"], fr)
            for b in tips:
                mine = posed_point(xf, b, bones[b][2])
                theirs = posed_tip_blender(arm, b, fr)
                worst = max(worst, math.dist(mine, theirs))
    ok &= say_bl(
        worst < 0.02 * max(1.0, bones["Pelvis"][1][2]),
        "selftest Blender pose = pure FK at the keys",
        f"worst {worst:.4f} studs on {','.join(tips)}",
    )
    act = bpy.data.actions[probe[0]]
    ok &= say_bl(act.frame_range[1] == clips[probe[0]]["frames"] and "loop" in act, "selftest frame range + loop flag")
    tel = next((n for n, c in clips.items() if "Impact" in c.get("markers", {})), None)
    if tel:
        mk = {m.name: m.frame for m in bpy.data.actions[tel].pose_markers}
        ok &= say_bl(mk.get("Impact") == clips[tel]["markers"]["Impact"], f"selftest {tel} Impact pose marker", str(mk))
    blend = os.path.join(tmp, f"{fam.id}.blend")
    bpy.ops.wm.save_as_mainfile(filepath=blend)
    settings = {
        "global_scale": 1.0,
        "apply_unit_scale": True,
        "axis_forward": "-Z",
        "axis_up": "Y",
        "calibrated": "selftest-only",
        "evidence": "rig_common selftest (temporary file)",
    }
    sp = os.path.join(tmp, "fbx_settings.json")
    json.dump(settings, open(sp, "w"))
    for cname in [probe[0]] + ([tel] if tel else []):
        bpy.ops.wm.open_mainfile(filepath=blend)
        bpy.data.objects[f"{fam.id}_{tpl}"].animation_data.action = bpy.data.actions[cname]
        bpy.context.scene.frame_set(1)  # the round trip re-imports into a fresh scene at frame 1: compare there
        out = os.path.join(tmp, f"{fam.id}_{cname}.fbx")
        good = export_fbx.export(out, export_fbx.load_settings(sp), [f"{fam.id}_{tpl}", f"{fam.id}_{tpl}_Proxy"], cname)
        back = {b.name for o in bpy.data.objects if o.type == "ARMATURE" for b in o.data.bones}
        ok &= say_bl(
            good and set(bones) <= back,
            f"selftest export {cname}.fbx round trip keeps the family bone names",
            f"{len(back)} bones back",
        )
    print(f"RIG {fam.id} BPY SELFTEST {'PASS' if ok else 'FAIL'} ({tmp})", flush=True)
    return ok


def export_clips(fam, template, blend, out_dir, settings_path=None):
    """One FBX per clip with the calibrated settings (PB4 §6/§7). Returns exit code (3 = settings missing)."""
    import bpy

    sys.path.insert(0, HERE)
    import export_fbx

    try:
        settings = export_fbx.load_settings(settings_path or export_fbx.SETTINGS)
    except SystemExit as e:
        print(f"RIG EXPORT SKIPPED: {e}", flush=True)
        return 3
    settings = dict(settings, bake_anim_simplify_factor=0.0)  # every baked key kept (adopted clips are not linear)
    ok = True
    for cname in fam.clips(template):
        bpy.ops.wm.open_mainfile(filepath=blend)
        act = bpy.data.actions[cname]
        bpy.data.objects[f"{fam.id}_{template}"].animation_data.action = act
        # the FBX bake samples the SCENE range: without this every clip exports as 250 frames
        bpy.context.scene.frame_start, bpy.context.scene.frame_end = int(act.frame_range[0]), int(act.frame_range[1])
        bpy.context.scene.render.fps = FPS
        # export_fbx's round trip measures the re-import at frame 1, where the importer puts the clip's first frame
        bpy.context.scene.frame_set(int(act.frame_range[0]))
        out = os.path.join(out_dir, f"{fam.meta['file_stem']}_{cname}.fbx")
        ok &= export_fbx.export(out, settings, [f"{fam.id}_{template}", f"{fam.id}_{template}_Proxy"], cname)
    print(f"RIG EXPORT {'PASS' if ok else 'FAIL'}: {out_dir}", flush=True)
    return 0 if ok else 1


def strip(fam, out_png, template=None, view="side"):
    """Pillow contact strip of every clip (no Blender): one row per clip, 5 frames each (0, ¼, ½, Impact or ¾, end),
    bones as lines from the side (+Y to the right) or the front, the ground line, markers in the label."""
    from PIL import Image, ImageDraw

    tname = template or fam.meta["base_template"]
    b = fam.bones(tname)
    clips = fam.clips(tname)
    pts = [p for _, h, t, _ in b.values() for p in (h, t)]
    ax = 1 if view == "side" else 0
    lo_h, hi_h = min(p[ax] for p in pts), max(p[ax] for p in pts)
    hi_z = max(p[2] for p in pts)
    span = max(hi_h - lo_h, hi_z) * 1.5
    cell = 150
    s = cell / span
    W = 130 + 5 * cell
    H = len(clips) * (cell + 18) + 30
    img = Image.new("RGB", (W, H), (36, 36, 40))
    d = ImageDraw.Draw(img)
    d.text(
        (8, 8), f"{fam.id} {fam.meta['title']} - template {tname}, {view} view, placeholder clips", fill=(230, 230, 230)
    )
    for row, (cname, c) in enumerate(clips.items()):
        y0 = 30 + row * (cell + 18)
        mk = c.get("markers", {})
        loop = " loop" if c["loop"] else ""
        d.multiline_text(
            (8, y0 + cell // 2 - 12), "\n".join((cname, str(c["frames"]) + " f" + loop)), fill=(230, 230, 230)
        )
        third = mk.get("Impact", round(c["frames"] * 0.75))
        frs = sorted({0, round(c["frames"] / 4), round(c["frames"] / 2), third, c["frames"]})
        while len(frs) < 5:
            frs.insert(-1, round(c["frames"] * 0.75))
        for col, fr in enumerate(frs[:5]):
            x0 = 130 + col * cell
            xf = pose(b, c["keys"], fr)
            gz = y0 + cell - 16
            d.line((x0 + 4, gz, x0 + cell - 4, gz), fill=(90, 90, 90))
            cx = x0 + cell / 2 - (lo_h + hi_h) / 2 * s
            for bn, (par, h, t, r) in b.items():
                if par is None:
                    continue
                ph, pt = posed_point(xf, bn, h), posed_point(xf, bn, t)
                sgn = 1 if view == "side" else -1
                col_ = (240, 170, 60) if "_L" in bn else ((90, 170, 250) if "_R" in bn else (220, 220, 220))
                d.line(
                    (cx + sgn * ph[ax] * s, gz - ph[2] * s, cx + sgn * pt[ax] * s, gz - pt[2] * s), fill=col_, width=2
                )
            tag = "Impact" if fr == mk.get("Impact") else ""
            d.text((x0 + 4, y0 + 2), f"f{fr} {tag}", fill=(200, 200, 120) if tag else (160, 160, 160))
    os.makedirs(os.path.dirname(os.path.abspath(out_png)), exist_ok=True)
    img.save(out_png)
    print(f"RIG STRIP {out_png} ({len(clips)} clips)", flush=True)
    return out_png


# ---- CLI used by every build_rig_<family>.py ----------------------------------------------------------------


def plan(fam, quiet=False):
    ok = True

    def say(cond, label):
        nonlocal ok
        if cond is None:
            print(f"INFO: {label}", flush=True)
            return
        if not quiet or not cond:
            print(f"{'PASS' if cond else 'FAIL'}: {label}", flush=True)
        ok &= bool(cond)

    check_family(fam, say)
    for name in fam.templates:
        b = fam.bones(name)
        lo = [min(min(h[i], t[i]) for _, h, t, _ in b.values()) for i in range(3)]
        hi = [max(max(h[i], t[i]) for _, h, t, _ in b.values()) for i in range(3)]
        v, f, _ = proxy(b)
        if not quiet:
            print(
                f"PLAN {fam.id}/{name}: {len(b)} bones, proxy {len(f)} tris, bone extents X,Y,Z = "
                f"{[round(hi[i] - lo[i], 3) for i in range(3)]}",
                flush=True,
            )
    for row in speed_report(fam):
        sp, tname, clip, sps, authored, factor, good = row
        exc = fam.meta.get("speed_exceptions", {}).get(sp)
        if not quiet or not (good or exc):
            print(
                f"{'PASS' if good else ('EXCEPTION' if exc else 'FAIL')}: {fam.id} speed {sp} ({tname}) {clip} "
                f"{sps} sps / authored {authored} -> x{factor}{' — ' + exc if exc and not good else ''}",
                flush=True,
            )
        ok &= good or bool(exc)
    if not quiet:
        clips = fam.clips()
        listing = ", ".join(n + ":" + str(c["frames"]) for n, c in clips.items())
        print(f"PLAN {fam.id} {'PASS' if ok else 'FAIL'}: {len(clips)} clips ({listing})", flush=True)
    return ok


def geometry_selftest(fam):
    ok = plan(fam, quiet=True)
    print(f"{'PASS' if ok else 'FAIL'}: {fam.id} plan (bones, clips, ground, contract, speed bands)", flush=True)

    def say(cond, label):
        nonlocal ok
        print(f"{'PASS' if cond else 'FAIL'}: {label}", flush=True)
        ok &= bool(cond)

    # adoption check on a synthetic library report: our own template under foreign names + the reverse map
    import tempfile

    tmp = tempfile.mkdtemp(prefix=f"rig_adopt_{fam.id}_")
    b = fam.bones(fam.meta["base_template"])
    foreign = {n: f"lib.{n.lower()}" for n in b}
    rep = [
        {
            "armature": "LIB",
            "bones": [{"name": foreign[n], "parent": foreign[p] if p else None} for n, (p, _h, _t, _r) in b.items()],
        }
    ]
    rp, mp = os.path.join(tmp, "rep.json"), os.path.join(tmp, "map.json")
    json.dump(rep, open(rp, "w"))
    json.dump({v: k for k, v in foreign.items()}, open(mp, "w"))
    verdict, det = adopt_check(fam, rp, mp)
    say(
        verdict == "ADOPTABLE",
        f"{fam.id}: a library skeleton with the same hierarchy under other names + its rename map -> {verdict}",
    )
    legs = [n for n in b if "Leg" in n or "Wing" in n or "Arm" in n]
    rep2 = [{"armature": "LIB", "bones": [x for x in rep[0]["bones"] if x["name"] not in {foreign[n] for n in legs}]}]
    json.dump(rep2, open(rp, "w"))
    verdict2, _ = adopt_check(fam, rp, mp)
    say(verdict2 == "NOT ADOPTABLE", f"NEGATIVE: {fam.id} library skeleton without its limb chains -> {verdict2}")
    # NEGATIVES on the contract: a 10× shorter server tell, a lost Impact marker
    clips = fam.clips()
    row = next((r for r in fam.mod.CONTRACT if r["mode"] == "lead"), None)
    if row:
        bad = dict(row, server_s=row["server_s"] / 10)
        say(
            bool(contract_problems(clips, [bad])),
            f"NEGATIVE: {fam.id} {row['kind']} with a 10× shorter server tell fails the {TELEGRAPH_RANGE} range",
        )
        broken = {k: dict(v) for k, v in clips.items()}
        broken[row["clip"]]["markers"] = {}
        say(bool(contract_problems(broken, [row])), f"NEGATIVE: {fam.id} {row['clip']} without its Impact marker fails")
    return ok


def main(mod):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    sys.path.insert(0, HERE)
    a = sys.argv[sys.argv.index("--") + 1 :] if "--" in sys.argv else []
    fam = Family(mod)
    try:
        import bpy  # noqa: F401

        have_bpy = True
    except ImportError:
        have_bpy = False

    def opt(n, d=None):
        return a[a.index(n) + 1] if n in a else d

    if "--plan" in a:
        return 0 if plan(fam) else 1
    if "--strip" in a:  # Pillow pose strip of every clip (system python)
        strip(fam, opt("--strip"), opt("--template"), opt("--view", "side"))
        return 0
    if "--check-adopt" in a:
        verdict, det = adopt_check(fam, opt("--check-adopt"), opt("--map"), opt("--template"))
        print(f"ADOPT {fam.id}: {verdict} {json.dumps(det)}", flush=True)
        return 0 if verdict != "NOT ADOPTABLE" else 1
    if "--selftest" in a:
        ok = geometry_selftest(fam)
        if have_bpy:
            import _bl

            ok &= blender_selftest(fam, _bl.say)
            print(f"SELFTEST {'PASS' if ok else 'FAIL'}", flush=True)
        else:
            print("INFO: no bpy here — geometry half only; run it inside Blender for the bpy half", flush=True)
            print(f"RIG {fam.id} GEOMETRY SELFTEST {'PASS' if ok else 'FAIL'}", flush=True)
        return 0 if ok else 1
    if not have_bpy:
        raise SystemExit("the rig build needs Blender (bpy); without it use --plan / --selftest / --check-adopt")
    import bpy

    tpl = opt("--template", fam.meta["base_template"])
    if tpl not in fam.templates:
        raise SystemExit(f"--template must be one of {sorted(fam.templates)}")
    ok = plan(fam, quiet=True)
    to_blender(fam, tpl)
    if opt("--save"):
        os.makedirs(os.path.dirname(os.path.abspath(opt("--save"))), exist_ok=True)
        bpy.ops.wm.save_as_mainfile(filepath=os.path.abspath(opt("--save")))
        print(f"INFO: saved {opt('--save')}", flush=True)
    print(
        f"BUILD_RIG {fam.id} {'PASS' if ok else 'FAIL'}: template {tpl}, {len(fam.bones(tpl))} bones, "
        f"{len(fam.clips(tpl))} clips",
        flush=True,
    )
    if opt("--export"):
        if not opt("--save"):
            raise SystemExit("--export needs --save (each clip re-opens the saved .blend)")
        return export_clips(fam, tpl, os.path.abspath(opt("--save")), opt("--export"), opt("--settings"))
    return 0 if ok else 1


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    args = sys.argv[1:]
    if "--emit-json" in args:
        sys.exit(0 if emit_json() else 1)
    if "--check-json" in args:
        sys.exit(0 if emit_json(check=True) else 1)
    if "--plan-all" in args:
        sys.exit(0 if all([plan(f) for f in load_families()]) else 1)
    raise SystemExit("usage: rig_common.py --emit-json | --check-json | --plan-all")
