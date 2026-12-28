"""rig_quadruped.py — the ONE quadruped skeleton + shared clips for small and large quadruped families.

PB4 §6 names: Root -> Pelvis -> Spine1 -> Spine2 -> Neck -> Head (+ Jaw, Ear_L/R, Snout_1/2),
Tail_1..3 on the Pelvis, FrontLeg_L/R_1..3 on Spine2 (elbow bends back), HindLeg_L/R_1..3 on the Pelvis (knee
forward, hock back: the animal bend, never a human knee). A game may adopt a library quadruped skeleton instead
(rename once in the library copy); `rig_common.adopt_check` compares that skeleton with this template. Until
then this procedural skeleton IS the template and its clips are placeholders that give the game something to play.
"""

import math

from rig_common import chain, mirror

LEG3 = ("_1", "_2", "_3")


def skeleton(p):
    hip, sh, bl = p["hip_h"], p["shoulder_h"], p["body_len"]
    hw, sw = p["hip_w"], p["shoulder_w"]
    br, lr, hr = p["body_r"], p["leg_r"], p["head_r"]
    b = {"Root": (None, (0.0, 0.0, 0.0), (0.0, 0.0, 0.25 * hip), 0.0)}
    pz = [hip + (sh - hip) * t for t in (0.0, 0.34, 0.67, 1.0)]
    py = [-0.15 * bl, 0.2 * bl, 0.55 * bl, 0.85 * bl]
    chain(b, ["Pelvis", "Spine1", "Spine2"], "Root", [(0.0, py[i], pz[i]) for i in range(4)], [br, br, br * 0.95])
    nk = p["neck_len"]
    neck_end = (0.0, py[3] + 0.55 * nk, sh + 0.8 * nk)
    chain(b, ["Neck"], "Spine2", [(0.0, py[3], sh), neck_end], [br * 0.6])
    hl = p["head_len"]
    head_end = (0.0, neck_end[1] + hl, neck_end[2] - 0.15 * hl)
    chain(b, ["Head"], "Neck", [neck_end, head_end], [hr])
    b["Jaw"] = (
        "Head",
        (0.0, neck_end[1] + 0.35 * hl, neck_end[2] - 0.55 * hr),
        (0.0, head_end[1] - 0.05 * hl, head_end[2] - 0.65 * hr),
        hr * 0.35,
    )
    sn = p["snout_len"]
    chain(
        b,
        ["Snout_1", "Snout_2"],
        "Head",
        [
            head_end,
            (0.0, head_end[1] + 0.5 * sn, head_end[2] - 0.15 * sn),
            (0.0, head_end[1] + 0.9 * sn, head_end[2] - 0.45 * sn),
        ],
        [hr * 0.35, hr * 0.25],
    )
    el = p["ear_len"]
    ear0 = (0.45 * hr, neck_end[1] + 0.3 * hl, neck_end[2] + 0.75 * hr)
    b["Ear_R"] = ("Head", ear0, (ear0[0] + 0.2 * el, ear0[1] - 0.1 * el, ear0[2] + el), hr * 0.18)
    tl, tr = p["tail_len"], p["tail_rise"]
    t0 = (0.0, py[0] - 0.05 * bl, hip + 0.05 * hip)
    pts = [t0] + [(0.0, t0[1] - tl * k / 3, t0[2] + tr * (k / 3) ** 1.5) for k in (1, 2, 3)]
    chain(b, ["Tail_1", "Tail_2", "Tail_3"], "Pelvis", pts, [p["tail_r"], p["tail_r"] * 0.85, p["tail_r"] * 0.7])
    fy = py[3] - 0.05 * bl
    chain(
        b,
        ["FrontLeg_R" + s for s in LEG3],
        "Spine2",
        [(sw, fy, sh), (sw, fy - 0.06 * sh, 0.55 * sh), (sw, fy + 0.02 * sh, 0.16 * sh), (sw, fy + 0.12 * sh, 0.0)],
        [lr * 1.15, lr, lr * 0.85],
    )
    hy = py[0] + 0.02 * bl
    chain(
        b,
        ["HindLeg_R" + s for s in LEG3],
        "Pelvis",
        [
            (hw, hy, hip),
            (hw, hy + 0.14 * hip, 0.55 * hip),
            (hw, hy - 0.10 * hip, 0.20 * hip),
            (hw, hy + 0.06 * hip, 0.0),
        ],
        [lr * 1.25, lr, lr * 0.85],
    )
    mirror(b)
    return b


FEET = ("FrontLeg_R_3", "FrontLeg_L_3", "HindLeg_R_3", "HindLeg_L_3")
LEG_CHAIN = ("HindLeg_R_1", "HindLeg_R_2", "HindLeg_R_3")


def _cyc(frames, n, fn):
    """keys at n evenly spaced frames 0 … frames (the last equals the first: loopable)."""
    out = []
    for k in range(n + 1):
        f = round(frames * k / n)
        out.append((f,) + fn((k % n) / n))
    return out


def _r(rx=0.0, ry=0.0, rz=0.0, tx=0.0, ty=0.0, tz=0.0):
    return ((round(rx, 3), round(ry, 3), round(rz, 3)), (round(tx, 5), round(ty, 5), round(tz, 5)))


def gait(frames, swing, phases, knee=26.0, n=8, spine=0.0, head=0.0, bob=0.0, hip_h=1.0):
    """In-place gait: hip swing (rx at leg _1) = swing·sin(2π(u+φ)); knee/elbow flex (−rx at _2, +rx at _3 to keep
    the paw level) only while the leg swings forward, so the planted foot never dips below the ground. Optional
    spine flex (Spine1), head nod (Neck) and an upward-only pelvis bob."""
    keys = {}
    for leg, ph in phases.items():

        def fn1(u, ph=ph):
            return _r(rx=swing * math.sin(2 * math.pi * (u + ph)))

        def fn2(u, ph=ph):
            lift = max(0.0, math.cos(2 * math.pi * (u + ph)))
            return _r(rx=-knee * lift)

        def fn3(u, ph=ph):
            lift = max(0.0, math.cos(2 * math.pi * (u + ph)))
            return _r(rx=0.8 * knee * lift)

        keys[leg + "_1"] = _cyc(frames, n, fn1)
        keys[leg + "_2"] = _cyc(frames, n, fn2)
        keys[leg + "_3"] = _cyc(frames, n, fn3)
    if spine:
        keys["Spine1"] = _cyc(frames, n, lambda u: _r(rx=spine * math.sin(4 * math.pi * u)))
    if head:
        keys["Neck"] = _cyc(frames, n, lambda u: _r(rx=head * math.sin(4 * math.pi * u + 1.0)))
    if bob:
        keys["Pelvis"] = _cyc(frames, n, lambda u: _r(tz=bob * hip_h * abs(math.sin(2 * math.pi * u))))
    return keys


WALK = {"HindLeg_R": 0.0, "FrontLeg_R": 0.25, "HindLeg_L": 0.5, "FrontLeg_L": 0.75}  # lateral-sequence walk
BOUND = {"HindLeg_R": 0.0, "HindLeg_L": 0.04, "FrontLeg_R": 0.5, "FrontLeg_L": 0.54}  # bound/gallop read


def poses(frames, table):
    """table: {bone: [(frame, rx, ry, rz[, tz])]} -> keys (frames clipped to the clip)."""
    out = {}
    for bone, rows in table.items():
        ks = []
        for row in rows:
            f, rx, ry, rz = row[:4]
            tz = row[4] if len(row) > 4 else 0.0
            ks.append((min(f, frames),) + _r(rx, ry, rz, tz=tz))
        out[bone] = ks
    return out


def base_clips(p, impact, walk=(16, 32.0), run=(8, 36.0)):
    """The family set every quadruped shares (PB4 §6): Idle, Walk, Run, Telegraph, Attack, Hit, Pop.
    walk / run = (frames, hip swing degrees): one Action serves every proportion template, so the authored speed
    scales with the template's leg length (rig_common.speed_report)."""
    hip = p.get("_pelvis_z", p["hip_h"])  # final studs (rig_common.Family.clips)
    c = {}
    c["Idle"] = {
        "frames": 60,
        "loop": True,
        "markers": {},
        "keys": {
            "Spine1": [(0,) + _r(), (30,) + _r(rx=1.5), (60,) + _r()],
            "Neck": [(0,) + _r(), (20,) + _r(rx=-3), (40,) + _r(rx=2), (60,) + _r()],
            "Tail_1": [(0,) + _r(rz=-8), (30,) + _r(rz=8), (60,) + _r(rz=-8)],
            "Ear_R": [(0,) + _r(), (44,) + _r(), (48,) + _r(ry=-20), (52,) + _r(), (60,) + _r()],
        },
    }
    wf, ws = walk
    rf, rs = run
    c["Walk"] = {
        "frames": wf,
        "loop": True,
        "swing_deg": ws,
        "duty": 0.5,
        "markers": {"Footstep": [0, wf // 4, wf // 2, 3 * wf // 4]},
        "keys": gait(wf, ws, WALK, knee=22, n=8 if wf % 8 == 0 else 4, head=3),
    }
    c["Run"] = {
        "frames": rf,
        "loop": True,
        "swing_deg": rs,
        "duty": 0.5,
        "markers": {"Footstep": [0, rf // 2]},
        "keys": gait(rf, rs, BOUND, knee=34, n=4, spine=6, head=4, bob=0.04, hip_h=hip),
    }
    t = impact + 6  # Telegraph: a wind-up that reads at 30 studs, the bite/charge starts on Impact
    c["Telegraph"] = {
        "frames": t,
        "loop": False,
        "markers": {"Impact": impact},
        "keys": poses(
            t,
            {
                "Neck": [(0, 0, 0, 0), (int(impact * 0.7), -22, 0, 0), (impact, 10, 0, 0), (t, 10, 0, 0)],
                "Head": [(0, 0, 0, 0), (int(impact * 0.7), 14, 0, 0), (impact, -6, 0, 0), (t, -6, 0, 0)],
                "Jaw": [(0, 0, 0, 0), (int(impact * 0.7), -20, 0, 0), (impact, -24, 0, 0), (t, 0, 0, 0)],
                "Ear_R": [(0, 0, 0, 0), (int(impact * 0.5), 0, -30, 0), (t, 0, -30, 0)],
                "Ear_L": [(0, 0, 0, 0), (int(impact * 0.5), 0, 30, 0), (t, 0, 30, 0)],
                "Tail_1": [(0, 0, 0, 0), (int(impact * 0.7), -30, 0, 0), (t, -30, 0, 0)],
                "FrontLeg_R_1": [(0, 0, 0, 0), (impact, 18, 0, 0), (t, 18, 0, 0)],
            },
        ),
    }
    c["Attack"] = {
        "frames": 18,
        "loop": False,
        "markers": {"Impact": 6},
        "keys": poses(
            18,
            {
                "Neck": [(0, 10, 0, 0), (6, -12, 0, 0), (18, 0, 0, 0)],
                "Head": [(0, -6, 0, 0), (6, 8, 0, 0), (18, 0, 0, 0)],
                "Jaw": [(0, -24, 0, 0), (5, -26, 0, 0), (6, 0, 0, 0), (18, 0, 0, 0)],
                "FrontLeg_R_1": [(0, 18, 0, 0), (6, 28, 0, 0), (18, 0, 0, 0)],
                "FrontLeg_L_1": [(0, 0, 0, 0), (6, 14, 0, 0), (18, 0, 0, 0)],
            },
        ),
    }
    c["Hit"] = {
        "frames": 10,
        "loop": False,
        "markers": {},
        "keys": poses(
            10,
            {
                "Spine1": [(0, 0, 0, 0), (3, 0, 0, 10), (10, 0, 0, 0)],
                "Neck": [(0, 0, 0, 0), (3, 18, 0, -8), (10, 0, 0, 0)],
                "Tail_1": [(0, 0, 0, 0), (3, -25, 0, 0), (10, 0, 0, 0)],
            },
        ),
    }
    c["Pop"] = {
        "frames": 12,
        "loop": False,
        "markers": {"Pop": 6},
        "keys": poses(
            12,
            {
                "Pelvis": [(0, 0, 0, 0, 0.0), (6, 0, 0, 0, 0.35 * hip), (12, 0, 0, 0, 0.5 * hip)],
                "Neck": [(0, 0, 0, 0), (6, 25, 0, 0), (12, 30, 0, 0)],
                "Tail_1": [(0, 0, 0, 0), (6, -40, 0, 0), (12, -45, 0, 0)],
                "FrontLeg_R_1": [(0, 0, 0, 0), (6, 0, -25, 0), (12, 0, -30, 0)],
                "FrontLeg_L_1": [(0, 0, 0, 0), (6, 0, 25, 0), (12, 0, 30, 0)],
                "HindLeg_R_1": [(0, 0, 0, 0), (6, 0, -25, 0), (12, 0, -30, 0)],
                "HindLeg_L_1": [(0, 0, 0, 0), (6, 0, 25, 0), (12, 0, 30, 0)],
            },
        ),
    }
    return c
