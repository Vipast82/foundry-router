"""envkit.py — shared plain-Python geometry + Blender + Studio-snippet helpers for environment kits,
so a kit builder only declares its palette, pieces and layout.

Conventions (PB4 §7/§9, ASSET_PIPELINE §7.1): 1 Blender unit = 1 stud, Z up, +Y = front, piece origin = base
centre (or the snap point the builder documents) on the ground, transforms applied, one material per mesh
(the kit's palette atlas), flat-shaded faces whose UVs sit in the centre of one swatch cell.
Roblox model space at the pivot: X = x, Y = z, Z = -y (the same mapping proved in Studio, after
export_fbx.py's calibrated 180° turn), yaw degrees = the Blender Z rotation (both counter-clockwise from above).

Shells are closed triangle meshes (checked: every edge used once each way, outward volume) unless made by
`decal()` — an open, single-sided top polygon used for flush paint (paver tops, pad markers) that sits a hair
above a closed body so no gap ever shows the ground.
This module never imports bpy at import time: the plain-Python half runs anywhere (Python 3.10+).
"""
import hashlib
import json
import math
import os
import re
import sys

LB, RB = "{", "}"  # literal braces inside f-strings and .format templates

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))

# ---- palette ------------------------------------------------------------------------------------------


class Palette:
    """A kit palette json (shape of palettes/base.json: family, grid, size, swatches[{name, hex}])."""

    def __init__(self, path):
        self.path = path
        self.data = json.load(open(path, encoding="utf-8"))
        self.grid = int(self.data["grid"])
        self.size = int(self.data["size"])
        self.family = self.data["family"]
        self.sw = {}
        for i, s in enumerate(self.data["swatches"]):
            col, row = i % self.grid, i // self.grid
            self.sw[s["name"]] = dict(s, index=i, uv=((col + 0.5) / self.grid, 1 - (row + 0.5) / self.grid), cell=(col, row))

    def rgb(self, name):
        h = self.sw[name]["hex"].lstrip("#")
        return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))

    def check_base(self, base_path=os.path.join(HERE, "palettes", "base.json")):
        """Every swatch must be a base.json swatch (same name AND hex) — asset bible §1 'palette swatches only'."""
        base = {s["name"]: s["hex"].upper() for s in json.load(open(base_path, encoding="utf-8"))["swatches"]}
        return [n for n, s in self.sw.items() if base.get(n) != s["hex"].upper()]


# ---- vectors ---------------------------------------------------------------------------------------------


def sub(a, b):
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def cross(a, b):
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def dot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def norm(a):
    ln = math.sqrt(dot(a, a)) or 1.0
    return (a[0] / ln, a[1] / ln, a[2] / ln)


# ---- shells -------------------------------------------------------------------------------------------------


class Shell:
    """Triangle shell. Swatch per face from its outward normal: top (nz > 0.7) / bottom (nz < -0.7) / side."""

    def __init__(self, top, side=None, bottom=None, closed=True):
        self.v, self.f, self.sw = [], [], []
        self.top, self.side = top, side or top
        self.bottom = bottom or side or top
        self.closed = closed

    def vert(self, p):
        self.v.append((float(p[0]), float(p[1]), float(p[2])))
        return len(self.v) - 1

    def tri(self, a, b, c):
        self.f.append((a, b, c))

    def normal(self, i):
        a, b, c = (self.v[k] for k in self.f[i])
        return norm(cross(sub(b, a), sub(c, a)))

    def area(self, i):
        a, b, c = (self.v[k] for k in self.f[i])
        n = cross(sub(b, a), sub(c, a))
        return 0.5 * math.sqrt(dot(n, n))

    def finish(self):
        if self.closed and signed_volume(self) < 0:
            self.f = [(a, c, b) for (a, b, c) in self.f]
        self.sw = []
        for i in range(len(self.f)):
            nz = self.normal(i)[2]
            self.sw.append(self.top if nz > 0.7 else self.bottom if nz < -0.7 else self.side)
        return self

    def transformed(self, fn):
        out = Shell(self.top, self.side, self.bottom, self.closed)
        out.v = [fn(p) for p in self.v]
        out.f = list(self.f)
        return out.finish()

    def swatches(self):
        return {self.top, self.side, self.bottom}


def signed_volume(sh):
    vol = 0.0
    for a, b, c in sh.f:
        vol += dot(sh.v[a], cross(sh.v[b], sh.v[c])) / 6.0
    return vol


def area2(poly):
    return sum(poly[i][0] * poly[(i + 1) % len(poly)][1] - poly[(i + 1) % len(poly)][0] * poly[i][1] for i in range(len(poly))) / 2


def _cross2(o, a, b):
    return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])


def _in_tri(p, a, b, c):
    d1, d2, d3 = _cross2(a, b, p), _cross2(b, c, p), _cross2(c, a, p)
    return not ((d1 < -1e-9 or d2 < -1e-9 or d3 < -1e-9) and (d1 > 1e-9 or d2 > 1e-9 or d3 > 1e-9))


def earclip(poly):
    """Triangulate a simple polygon (any winding) -> index triples in the polygon's own winding."""
    n = len(poly)
    idx = list(range(n))
    ccw = area2(poly) > 0
    tris = []
    while len(idx) > 3:
        for i in range(len(idx)):
            a, b, c = idx[i - 1], idx[i], idx[(i + 1) % len(idx)]
            cr = _cross2(poly[a], poly[b], poly[c])
            if (cr <= 1e-12) if ccw else (cr >= -1e-12):
                continue
            if any(_in_tri(poly[p], poly[a], poly[b], poly[c]) for p in idx if p not in (a, b, c)):
                continue
            tris.append((a, b, c))
            idx.pop(i)
            break
        else:
            raise ValueError("earclip: no ear found (self-intersecting or degenerate polygon)")
    tris.append(tuple(idx))
    return tris


def clean_poly(pts, eps=1e-6):
    out = []
    for p in pts:
        if not out or abs(p[0] - out[-1][0]) > eps or abs(p[1] - out[-1][1]) > eps:
            out.append(p)
    if len(out) > 1 and abs(out[0][0] - out[-1][0]) <= eps and abs(out[0][1] - out[-1][1]) <= eps:
        out.pop()
    # drop collinear points
    k = 0
    while k < len(out) and len(out) > 3:
        a, b, c = out[k - 1], out[k], out[(k + 1) % len(out)]
        if abs(_cross2(a, b, c)) < 1e-9:
            out.pop(k)
        else:
            k += 1
    return out


def prism(poly, t0, t1, axis, top, side=None, bottom=None):
    """Extrude a simple 2D polygon. axis 'z': poly (x, y), t = z; 'y': poly (x, z), t = y; 'x': poly (y, z), t = x."""
    def m(p, t):
        if axis == "z":
            return (p[0], p[1], t)
        if axis == "y":
            return (p[0], t, p[1])
        return (t, p[0], p[1])
    sh = Shell(top, side, bottom)
    n = len(poly)
    lo = [sh.vert(m(p, t0)) for p in poly]
    hi = [sh.vert(m(p, t1)) for p in poly]
    for a, b, c in earclip(poly):
        sh.tri(hi[a], hi[b], hi[c])
        sh.tri(lo[a], lo[c], lo[b])
    # earclip keeps the polygon's own winding, so the cap boundary always runs i -> i+1 and the side quads
    # must run the other way for either winding (finish() then flips the whole shell outward if needed)
    for i in range(n):
        j = (i + 1) % n
        sh.tri(lo[i], lo[j], hi[j])
        sh.tri(lo[i], hi[j], hi[i])
    return sh.finish()


def box(x0, y0, z0, x1, y1, z1, top, side=None, bottom=None):
    return prism([(x0, y0), (x1, y0), (x1, y1), (x0, y1)], z0, z1, "z", top, side, bottom)


def loft(rings, top, side=None, bottom=None):
    """Closed solid through horizontal rings [(z, poly)], bottom to top; every poly has the same vertex count
    and winding (convex polys; the caps are ear-clipped)."""
    sh = Shell(top, side, bottom)
    loops = [[sh.vert((x, y, z)) for (x, y) in poly] for (z, poly) in rings]
    n = len(rings[0][1])
    for a, b, c in earclip(rings[-1][1]):
        sh.tri(loops[-1][a], loops[-1][b], loops[-1][c])
    for a, b, c in earclip(rings[0][1]):
        sh.tri(loops[0][a], loops[0][c], loops[0][b])
    for lo, hi in zip(loops, loops[1:]):
        for i in range(n):
            j = (i + 1) % n
            sh.tri(lo[i], lo[j], hi[j])
            sh.tri(lo[i], hi[j], hi[i])
    return sh.finish()


def rect(x0, y0, x1, y1):
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]


def chamfer_rect(x0, y0, x1, y1, c):
    return [(x0 + c, y0), (x1 - c, y0), (x1, y0 + c), (x1, y1 - c), (x1 - c, y1), (x0 + c, y1), (x0, y1 - c), (x0, y0 + c)]


def cbox(x0, y0, z0, x1, y1, z1, ch, top, side=None, bottom=None, corner=0.0):
    """Box whose top edges are chamfered by `ch` (a frustum lip); `corner` > 0 also chamfers the vertical edges
    (octagonal footprint) — the chunky toy bevel of the style lock."""
    if corner > 0:
        lo = chamfer_rect(x0, y0, x1, y1, corner)
        hi = chamfer_rect(x0 + ch, y0 + ch, x1 - ch, y1 - ch, max(corner - ch * 0.4, 0.01))
    else:
        lo = rect(x0, y0, x1, y1)
        hi = rect(x0 + ch, y0 + ch, x1 - ch, y1 - ch)
    return loft([(z0, lo), (z1 - ch, lo), (z1, hi)], top, side, bottom)


def ngon(cx, cy, r, n, phase=None):
    phase = math.pi / n if phase is None else phase
    return [(cx + r * math.cos(phase + 2 * math.pi * k / n), cy + r * math.sin(phase + 2 * math.pi * k / n)) for k in range(n)]


def lathe(cx, cy, rings, n, top, side=None, bottom=None, phase=None):
    """Closed solid of revolution about a vertical axis: rings = [(z, r)] bottom to top, all r > 0."""
    return loft([(z, ngon(cx, cy, r, n, phase)) for (z, r) in rings], top, side, bottom)


def tube(p0, p1, r, n, swatch, end_swatch=None):
    """Closed n-sided cylinder between two 3D points (poles, pipes, ropes)."""
    d = sub(p1, p0)
    ln = math.sqrt(dot(d, d))
    w = norm(d)
    u = norm(cross(w, (0, 0, 1) if abs(w[2]) < 0.9 else (1, 0, 0)))
    v = cross(w, u)
    sh = Shell(end_swatch or swatch, swatch, end_swatch or swatch)
    lo, hi = [], []
    for k in range(n):
        a = 2 * math.pi * (k + 0.5) / n
        off = tuple(r * (math.cos(a) * u[i] + math.sin(a) * v[i]) for i in range(3))
        lo.append(sh.vert(tuple(p0[i] + off[i] for i in range(3))))
        hi.append(sh.vert(tuple(p0[i] + off[i] + d[i] for i in range(3))))
    for k in range(1, n - 1):
        sh.tri(lo[0], lo[k + 1], lo[k])
        sh.tri(hi[0], hi[k], hi[k + 1])
    for k in range(n):
        j = (k + 1) % n
        sh.tri(lo[k], lo[j], hi[j])
        sh.tri(lo[k], hi[j], hi[k])
    _ = ln
    sh.finish()
    # side faces of a slanted tube can read as 'top'; keep the swatch rule explicit
    sh.sw = [sh.top if (abs(sh.normal(i)[0] * w[0] + sh.normal(i)[1] * w[1] + sh.normal(i)[2] * w[2]) > 0.9) else swatch
             for i in range(len(sh.f))]
    return sh


def decal(poly, z, swatch):
    """Open single-sided polygon facing +Z at height z (flush paint: paver faces, pad markers)."""
    sh = Shell(swatch, swatch, swatch, closed=False)
    ids = [sh.vert((p[0], p[1], z)) for p in poly]
    ccw = area2(poly) > 0
    for a, b, c in earclip(poly):
        sh.tri(ids[a], ids[b], ids[c]) if ccw else sh.tri(ids[a], ids[c], ids[b])
    return sh.finish()


def clip_convex(subject, clip):
    """Sutherland–Hodgman: subject polygon clipped by a CONVEX counter-clockwise polygon."""
    out = list(subject)
    for i in range(len(clip)):
        a, b = clip[i], clip[(i + 1) % len(clip)]
        inp, out = out, []
        if not inp:
            break

        def inside(p):
            return _cross2(a, b, p) >= -1e-9

        def inter(p, q):
            x1, y1, x2, y2 = p[0], p[1], q[0], q[1]
            x3, y3, x4, y4 = a[0], a[1], b[0], b[1]
            den = (x1 - x2) * (y3 - y4) - (y1 - y2) * (x3 - x4)
            t = ((x1 - x3) * (y3 - y4) - (y1 - y3) * (x3 - x4)) / den
            return (x1 + t * (x2 - x1), y1 + t * (y2 - y1))
        for k in range(len(inp)):
            p, q = inp[k - 1], inp[k]
            if inside(q):
                if not inside(p):
                    out.append(inter(p, q))
                out.append(q)
            elif inside(p):
                out.append(inter(p, q))
    return clean_poly(out) if len(out) >= 3 else []


def arc_pts(cx, cy, r, a0, a1, n):
    return [(cx + r * math.cos(math.radians(a0 + (a1 - a0) * k / n)), cy + r * math.sin(math.radians(a0 + (a1 - a0) * k / n)))
            for k in range(n + 1)]


# ---- pieces + placements ------------------------------------------------------------------------------------


class Piece:
    """One kit piece = one MeshPart. collide: Box-collision solid (CanCollide true, CanQuery false);
    otherwise visual-only dressing (CanCollide / CanTouch / CanQuery false). cast_shadow False for flat/small dressing."""

    def __init__(self, name, shells, sockets=None, collide=False, cast_shadow=True, note="", source="CUSTOM"):
        self.name, self.shells = name, shells
        self.sockets = sockets or {}  # socket -> ((x, y, z), (fx, fy, fz))
        self.collide, self.cast_shadow, self.note, self.source = collide, cast_shadow, note, source

    @property
    def tris(self):
        return sum(len(s.f) for s in self.shells)

    def bbox(self):
        pts = [p for s in self.shells for p in s.v]
        return [min(p[i] for p in pts) for i in range(3)], [max(p[i] for p in pts) for i in range(3)]

    def swatches(self):
        return set().union(*(s.swatches() for s in self.shells))


def rot2(a_deg, x, y):
    exact = {0: (1, 0), 90: (0, 1), 180: (-1, 0), 270: (0, -1)}
    c, s = exact.get(a_deg % 360) or (math.cos(math.radians(a_deg)), math.sin(math.radians(a_deg)))
    return (x * c - y * s, x * s + y * c)


def compose(parent_pos, parent_rot, local_pos, local_rot=0):
    """Child placement in the parent's frame -> world (pos, rot)."""
    x, y = rot2(parent_rot, local_pos[0], local_pos[1])
    z = local_pos[2] if len(local_pos) > 2 else 0.0
    return (round(parent_pos[0] + x, 6), round(parent_pos[1] + y, 6), round(parent_pos[2] + z, 6)), (parent_rot + local_rot) % 360


def placed_shells(piece, pos, rot):
    def fn(q):
        x, y = rot2(rot, q[0], q[1])
        return (x + pos[0], y + pos[1], q[2] + pos[2])
    return [s.transformed(fn) for s in piece.shells]


def to_roblox(p):
    return (p[0], p[2], -p[1])


# ---- checks -------------------------------------------------------------------------------------------------


def closed_and_outward(sh):
    edges = {}
    for a, b, c in sh.f:
        for e in ((a, b), (b, c), (c, a)):
            edges[e] = edges.get(e, 0) + 1
    for (a, b), k in edges.items():
        if k != 1 or edges.get((b, a), 0) != 1:
            return False, f"edge {a}-{b} used {k}x / reverse {edges.get((b, a), 0)}x"
    return (signed_volume(sh) > 0), f"volume {signed_volume(sh):.3f}"


def shell_report(pieces):
    """-> (bad list, smallest triangle area) over every closed shell; decals only need upward normals."""
    bad, tiny = [], 1e9
    for p in pieces.values():
        for k, s in enumerate(p.shells):
            if s.closed:
                c, why = closed_and_outward(s)
                if not c:
                    bad.append(f"{p.name}#{k}: {why}")
            elif any(s.normal(i)[2] < 0.99 for i in range(len(s.f))):
                bad.append(f"{p.name}#{k}: decal not facing +Z")
            tiny = min(tiny, min(s.area(i) for i in range(len(s.f))))
    return bad, tiny


def point_in_shell(sh, p):
    hits = 0
    for a, b, c in sh.f:
        if _ray_tri(p, (1.0, 0.000123, 0.000271), sh.v[a], sh.v[b], sh.v[c]):
            hits += 1
    return hits % 2 == 1


def _ray_tri(o, d, a, b, c):
    e1, e2 = sub(b, a), sub(c, a)
    h = cross(d, e2)
    det = dot(e1, h)
    if abs(det) < 1e-12:
        return False
    f = 1.0 / det
    s = sub(o, a)
    u = f * dot(s, h)
    if u < 0 or u > 1:
        return False
    q = cross(s, e1)
    v = f * dot(d, q)
    if v < 0 or u + v > 1:
        return False
    return f * dot(e2, q) > 1e-9


def top_hit(shells, x, y, z_from=100.0):
    """Highest surface z under (x, y) over the given shells (downward ray), or None."""
    best = None
    for s in shells:
        for a, b, c in s.f:
            A, B, C = s.v[a], s.v[b], s.v[c]
            if _in_tri((x, y), (A[0], A[1]), (B[0], B[1]), (C[0], C[1])) and abs(area2([A[:2], B[:2], C[:2]])) > 1e-12:
                n = cross(sub(B, A), sub(C, A))
                if abs(n[2]) < 1e-12:
                    continue
                z = A[2] - (n[0] * (x - A[0]) + n[1] * (y - A[1])) / n[2]
                if z <= z_from and (best is None or z > best):
                    best = z
    return best


# ---- layout json / text --------------------------------------------------------------------------------------


def piece_rows(pieces, placements):
    rows = {}
    for name, p in sorted(pieces.items()):
        lo, hi = p.bbox()
        c = [(lo[i] + hi[i]) / 2 for i in range(3)]
        size = [hi[i] - lo[i] for i in range(3)]
        rows[name] = {"tris": p.tris, "bbox_blender": [[round(x, 4) for x in lo], [round(x, 4) for x in hi]],
                      "centre_roblox": [round(x, 4) for x in to_roblox(c)],
                      "size_roblox": [round(size[0], 4), round(size[2], 4), round(size[1], 4)],
                      "sockets": {k: {"pos": list(v[0]), "facing": list(v[1])} for k, v in p.sockets.items()},
                      "collide": p.collide, "cast_shadow": p.cast_shadow, "source": p.source, "note": p.note,
                      "swatches": sorted(p.swatches()),
                      "placed": sum(1 for pl in placements if pl["piece"] == name)}
    return rows


def layout_text(obj):
    text = json.dumps(obj, indent=1, ensure_ascii=False)
    text = re.sub(r"\[\s+([^\[\]{}]*?)\s+\]", lambda m: "[" + " ".join(m.group(1).split()) + "]", text)
    text = re.sub(r"\[\s+(\[[^\[\]{}]*\](?:,\s+\[[^\[\]{}]*\])*)\s+\]", lambda m: "[" + " ".join(m.group(1).split()) + "]", text)
    return text + "\n"


# ---- previews (system python + Pillow + numpy) -----------------------------------------------------------------


def raster(tris, w, h, project, depth, cull, pal, light=(-0.35, 0.55, 0.85), bg=(46, 48, 54)):
    """Flat-shaded z-buffer raster. tris: [(verts3, normal, swatch)]. depth(p) smaller = nearer."""
    import numpy as np
    from PIL import Image, ImageDraw
    light = norm(light)
    rgb = np.zeros((h, w, 3), dtype=np.uint8)
    rgb[:, :] = bg
    zb = np.full((h, w), np.inf)
    for vs, n, swn in tris:
        if cull(n):
            continue
        (x0, y0), (x1, y1), (x2, y2) = (project(p) for p in vs)
        d0, d1, d2 = (depth(p) for p in vs)
        bx0, bx1 = max(int(math.floor(min(x0, x1, x2))), 0), min(int(math.ceil(max(x0, x1, x2))), w - 1)
        by0, by1 = max(int(math.floor(min(y0, y1, y2))), 0), min(int(math.ceil(max(y0, y1, y2))), h - 1)
        if bx1 < bx0 or by1 < by0:
            continue
        den = (y1 - y2) * (x0 - x2) + (x2 - x1) * (y0 - y2)
        if abs(den) < 1e-12:
            continue
        xs, ys = np.meshgrid(np.arange(bx0, bx1 + 1) + 0.5, np.arange(by0, by1 + 1) + 0.5)
        a = ((y1 - y2) * (xs - x2) + (x2 - x1) * (ys - y2)) / den
        b = ((y2 - y0) * (xs - x2) + (x0 - x2) * (ys - y2)) / den
        c = 1 - a - b
        inside = (a >= -1e-6) & (b >= -1e-6) & (c >= -1e-6)
        z = a * d0 + b * d1 + c * d2
        sub_z = zb[by0:by1 + 1, bx0:bx1 + 1]
        win = inside & (z < sub_z - 1e-6)
        sub_z[win] = z[win]
        k = 0.45 + 0.55 * max(0.0, dot(n, light))
        col = tuple(min(255, int(ch * k)) for ch in pal.rgb(swn))
        rgb[by0:by1 + 1, bx0:bx1 + 1][win] = col
    img = Image.fromarray(rgb, "RGB")
    return img, ImageDraw.Draw(img)


def tri_list(shells):
    out = []
    for s in shells:
        for i, f in enumerate(s.f):
            out.append(([s.v[k] for k in f], s.normal(i), s.sw[i]))
    return out


def q34_view(tris, pal, W=1500, H=1000, el=38, az=-28, margin=40, labels=()):
    """Orthographic elevated 3/4 view fitted to the image (concept camera). labels: [(text, (x, y, z))]."""
    from PIL import ImageFont
    el_, az_ = math.radians(el), math.radians(az)
    fwd = norm((math.sin(az_) * math.cos(el_), -math.cos(az_) * math.cos(el_), -math.sin(el_)))
    right = norm(cross(fwd, (0, 0, 1)))
    up = cross(right, fwd)
    xs = [dot(p, right) for t in tris for p in t[0]]
    ys = [dot(p, up) for t in tris for p in t[0]]
    s = min((W - 2 * margin) / (max(xs) - min(xs) or 1), (H - 2 * margin) / (max(ys) - min(ys) or 1))
    mx, my = (max(xs) + min(xs)) / 2, (max(ys) + min(ys)) / 2

    def proj(p):
        return (W / 2 + (dot(p, right) - mx) * s, H / 2 - (dot(p, up) - my) * s)
    img, d = raster(tris, W, H, proj, lambda p: dot(p, fwd), lambda n: dot(n, fwd) >= -0.02, pal)
    font = ImageFont.load_default()
    for text, p in labels:
        x, y = proj(p)
        d.text((x - 3 * len(text), y + 4), text, fill=(255, 255, 255), font=font)
    return img


def top_view(tris, pal, ppu, extent, labels=()):
    """Top-down orthographic: extent = (x0, y0, x1, y1) Blender studs; +Y up on the image."""
    from PIL import ImageFont
    x0, y0, x1, y1 = extent
    W, H = int((x1 - x0) * ppu), int((y1 - y0) * ppu)

    def proj(p):
        return ((p[0] - x0) * ppu, (y1 - p[1]) * ppu)
    img, d = raster(tris, W, H, proj, lambda p: -p[2], lambda n: n[2] <= 0.05, pal)
    font = ImageFont.load_default()
    for text, p in labels:
        x, y = proj(p)
        d.text((x + 3, y - 5), text, fill=(255, 255, 255), font=font)
    return img, proj, d


def kit_strip(pieces, names_rows, pal, W=1900, H=800, gap=6.0):
    """Every unique piece once, side by side, one 3/4 camera (the concept's 'detached reusable pieces' row)."""
    tris, labels = [], []
    for r, names in enumerate(names_rows):
        cursor = 0.0
        for name in names:
            pc = pieces[name]
            lo, hi = pc.bbox()
            dx, dy = cursor - lo[0], -48.0 * r - (lo[1] + hi[1]) / 2
            moved = [s.transformed(lambda q, dx=dx, dy=dy: (q[0] + dx, q[1] + dy, q[2])) for s in pc.shells]
            tris += tri_list(moved)
            labels.append((name, (dx + (lo[0] + hi[0]) / 2, dy + lo[1] - 2, 0)))
            cursor += (hi[0] - lo[0]) + gap
    return q34_view(tris, pal, W, H, el=30, az=-18, labels=labels)


# ---- Blender half ----------------------------------------------------------------------------------------------


def bl_material(pal, atlas_png):
    sys.path.insert(0, HERE)
    import palette_remap
    if atlas_png and not os.path.exists(atlas_png):
        palette_remap.make_atlas(pal.path, atlas_png)
    return palette_remap.atlas_material(pal.family, atlas_png)


def bl_mesh(name, shells, mat, pal):
    import bpy
    verts, faces, sws = [], [], []
    for sh in shells:
        base = len(verts)
        verts += sh.v
        faces += [tuple(base + k for k in f) for f in sh.f]
        sws += sh.sw
    me = bpy.data.meshes.new(name)
    me.from_pydata(verts, [], faces)
    me.validate(clean_customdata=False)
    me.update()
    if len(me.polygons) != len(faces):
        raise SystemExit(f"{name}: {len(faces) - len(me.polygons)} degenerate face(s) removed by validate()")
    uv = me.uv_layers.new(name="UVMap")
    for poly in me.polygons:
        for li in poly.loop_indices:
            uv.data[li].uv = pal.sw[sws[poly.index]]["uv"]
        poly.use_smooth = False
    me.materials.append(mat)
    return me


def bl_clear(coll_name, prefixes=()):
    import bpy
    coll = bpy.data.collections.get(coll_name)
    if coll:
        for o in list(coll.objects):
            bpy.data.objects.remove(o, do_unlink=True)
        bpy.data.collections.remove(coll)
    for me in [m for m in bpy.data.meshes if m.users == 0 and any(m.name.startswith(p) for p in prefixes)]:
        bpy.data.meshes.remove(me)


def bl_collection(name):
    import bpy
    c = bpy.data.collections.new(name)
    bpy.context.scene.collection.children.link(c)
    return c


def bl_empty(name, loc, facing, coll, size=2.0, props=None):
    """ATT_<Anchor> empty: arrow (+Z of the empty) turned to the horizontal facing (fx, fy, 0)."""
    import bpy
    e = bpy.data.objects.new(name, None)
    e.empty_display_type = "SINGLE_ARROW"
    e.empty_display_size = size
    e.location = loc
    fx, fy = facing[0], facing[1]
    if abs(facing[2]) > 0.99:
        e.rotation_euler = (0, 0, 0) if facing[2] > 0 else (math.pi, 0, 0)
    else:
        e.rotation_euler = (math.radians(90), 0, math.atan2(fx, -fy))
    for k, v in (props or {}).items():
        e[k] = v
    coll.objects.link(e)
    return e


def bl_r15(name, x, y, coll=None):
    import bpy
    me = bpy.data.meshes.new(name)
    v = [(x - 1, y - 0.5, 0), (x + 1, y - 0.5, 0), (x + 1, y + 0.5, 0), (x - 1, y + 0.5, 0)]
    v += [(px, py, 5.2) for (px, py, _z) in v]
    me.from_pydata(v, [(0, 1), (1, 2), (2, 3), (3, 0), (4, 5), (5, 6), (6, 7), (7, 4), (0, 4), (1, 5), (2, 6), (3, 7)], [])
    r = bpy.data.objects.new(name, me)
    r.display_type = "WIRE"
    r.hide_render = True
    (coll or bpy.context.scene.collection).objects.link(r)
    return r


# ---- Studio command-bar assembly snippet ---------------------------------------------------------------------------


def emit_luau(asset_id, layout, out_path, origin="CFrame.new(0, 0, -900)", extra_lines=(), decal_image=""):
    """Generated Studio snippet: builds Workspace[<asset_id>] from the imported kit model Workspace[<asset_id>_kit]
    (one MeshPart per piece), applies the visual/collision flags (a piece row with "material"/"color" gets that
    Material + Color and no texture, e.g. a Neon glow; a box with "decal" gets a Decal of `decal_image` on that face) (Box fidelity via CreateMeshPartAsync + ApplyMesh,
    ASSET_PIPELINE §7.6), places every placement, makes the named Attachments, and prints PASS/FAIL lines:
    pieces placed, MeshPart size vs the layout (worst delta), anchors made."""
    digest = hashlib.sha1(layout_text(layout).encode("utf-8")).hexdigest()[:10]
    L = [f"-- {os.path.basename(out_path)} — GENERATED by tools/blender/envkit.py emit_luau (layout sha1 {digest})",
         f"-- Studio command bar / execute_luau, edit mode. Builds Workspace[\"{asset_id}\"] from the imported kit model",
         f"-- Workspace[\"{asset_id}_kit\"] (one MeshPart per piece). Never touches Workspace.Map.",
         f"local KIT_NAME = \"{asset_id}_kit\"",
         f"local OUT_NAME = \"{asset_id}\"",
         f"local ORIGIN = {origin} -- far from the live map",
         "local AssetService = game:GetService(\"AssetService\")",
         f"local DECAL_IMAGE = \"{decal_image}\" -- Image id for boxes with a decal face",
         "-- piece -> { centre (Roblox, piece frame), size (Roblox), collide, castShadow, material?, color? }",
         "local PIECES = {"]
    for name, p in layout["pieces"].items():
        c, s = p["centre_roblox"], p["size_roblox"]
        extra = ""
        if p.get("material"):
            h = p.get("color", "#FFFFFF").lstrip("#")
            extra = f", Enum.Material.{p['material']}, Color3.fromRGB({int(h[0:2], 16)}, {int(h[2:4], 16)}, {int(h[4:6], 16)})"
        L.append(f"    [\"{name}\"] = {LB} Vector3.new({c[0]}, {c[1]}, {c[2]}), Vector3.new({s[0]}, {s[1]}, {s[2]}), "
                 f"{str(p['collide']).lower()}, {str(p['cast_shadow']).lower()}{extra} {RB},")
    L.append("}")
    L.append("-- id, piece, X, Y, Z (Roblox model space), yaw degrees, group")
    L.append("local PLACE = {")
    for pl in layout["placements"]:
        r = to_roblox(pl["pos"])
        L.append(f"    {LB} \"{pl['id']}\", \"{pl['piece']}\", {r[0]}, {r[1]}, {r[2]}, {pl['rot']}, \"{pl['group']}\" {RB},")
    L.append("}")
    L.append("-- anchor name, carrier placement id, X, Y, Z, look X, Y, Z (Roblox model space)")
    L.append("local ANCHORS = {")
    for a in layout["anchors"]:
        r, f = a["roblox"], a["facing_roblox"]
        L.append(f"    {LB} \"{a['name']}\", \"{a['carrier']}\", {r[0]}, {r[1]}, {r[2]}, {f[0]}, {f[1]}, {f[2]} {RB},")
    L.append("}")
    L.append("-- named boxes (Studio creates invisible parts): name, X, Y, Z, size X, Y, Z, decal face or \"\"")
    L.append("local BOXES = {")
    for b in layout.get("boxes", []):
        lo, hi = to_roblox(b["min"]), to_roblox(b["max"])
        cen = [round((lo[i] + hi[i]) / 2, 4) for i in range(3)]
        siz = [round(abs(hi[i] - lo[i]), 4) for i in range(3)]
        L.append(f"    {LB} \"{b['name']}\", {cen[0]}, {cen[1]}, {cen[2]}, {siz[0]}, {siz[1]}, {siz[2]}, \"{b.get('decal', '')}\" {RB},")
    L.append("}")
    L += [
        "local kit = workspace:FindFirstChild(KIT_NAME)",
        "assert(kit, \"load the kit model first and name it \" .. KIT_NAME)",
        "local old = workspace:FindFirstChild(OUT_NAME)",
        "if old then",
        "    old:Destroy()",
        "end",
        "local model = Instance.new(\"Model\")",
        "model.Name = OUT_NAME",
        "local groups = {}",
        "local function group(name)",
        "    if not groups[name] then",
        "        local g = Instance.new(\"Model\")",
        "        g.Name = name",
        "        g.Parent = model",
        "        groups[name] = g",
        "    end",
        "    return groups[name]",
        "end",
        "local boxSrc = {}",
        "local placed, missing, worst, worstName, boxed = 0, {}, 0, \"\", 0",
        "local carriers = {}",
        "for _, p in PLACE do",
        "    local src = kit:FindFirstChild(p[2], true)",
        "    if not (src and src:IsA(\"MeshPart\")) then",
        "        table.insert(missing, p[2])",
        "        continue",
        "    end",
        "    local info = PIECES[p[2]]",
        "    local part = src:Clone()",
        "    part.Name = p[1]",
        "    part.Anchored = true",
        "    part.CanCollide = info[3]",
        "    part.CanTouch = false",
        "    part.CanQuery = false",
        "    part.CastShadow = info[4]",
        "    local tex = part.TextureID",
        "    if boxSrc[p[2]] == nil then",
        "        local ok, res = pcall(function()",
        "            return AssetService:CreateMeshPartAsync(Content.fromUri(part.MeshId), {",
        "                CollisionFidelity = Enum.CollisionFidelity.Box,",
        "                RenderFidelity = Enum.RenderFidelity.Automatic,",
        "            })",
        "        end)",
        "        boxSrc[p[2]] = ok and res or false",
        "    end",
        "    if typeof(boxSrc[p[2]]) == \"Instance\" then",
        "        local size = part.Size",
        "        part:ApplyMesh(boxSrc[p[2]])",
        "        part.Size, part.TextureID = size, tex",
        "    end",
        "    if part.CollisionFidelity == Enum.CollisionFidelity.Box then",
        "        boxed += 1",
        "    end",
        "    pcall(function()",
        "        part.RenderFidelity = Enum.RenderFidelity.Automatic",
        "    end)",
        "    if info[5] then",
        "        part.TextureID = \"\"",
        "        part.Material = info[5]",
        "        part.Color = info[6]",
        "    end",
        "    part.PivotOffset = CFrame.new()",
        "    local d = (part.Size - info[2]).Magnitude",
        "    if d > worst then",
        "        worst, worstName = d, p[2]",
        "    end",
        "    part.CFrame = ORIGIN * CFrame.new(p[3], p[4], p[5]) * CFrame.Angles(0, math.rad(p[6]), 0) * CFrame.new(info[1])",
        "    part.Parent = group(p[7])",
        "    carriers[p[1]] = part",
        "    placed += 1",
        "end",
        "local made = 0",
        "for _, a in ANCHORS do",
        "    local carrier = carriers[a[2]]",
        "    if not carrier then",
        "        table.insert(missing, a[1] .. \"@\" .. a[2])",
        "        continue",
        "    end",
        "    local att = Instance.new(\"Attachment\")",
        "    att.Name = a[1]",
        "    att.Parent = carrier",
        "    local pos = Vector3.new(a[3], a[4], a[5])",
        "    att.WorldCFrame = ORIGIN * CFrame.lookAt(pos, pos + Vector3.new(a[6], a[7], a[8]))",
        "    made += 1",
        "end",
        "for _, b in BOXES do",
        "    local bx = Instance.new(\"Part\")",
        "    bx.Name = b[1]",
        "    bx.Anchored = true",
        "    bx.CanCollide = false",
        "    bx.CanQuery = false",
        "    bx.CanTouch = false",
        "    bx.Transparency = 1",
        "    bx.CastShadow = false",
        "    bx.Size = Vector3.new(b[5], b[6], b[7])",
        "    bx.CFrame = ORIGIN * CFrame.new(b[2], b[3], b[4])",
        "    if b[8] ~= \"\" and DECAL_IMAGE ~= \"\" then",
        "        local dc = Instance.new(\"Decal\")",
        "        dc.Name = b[1] .. \"_Decal\"",
        "        dc.Face = Enum.NormalId[b[8]]",
        "        dc.Texture = DECAL_IMAGE",
        "        dc.Parent = bx",
        "    end",
        "    bx.Parent = group(\"Zones\")",
        "end",
        "model.WorldPivot = ORIGIN",
        "model.Parent = workspace",
    ]
    L += list(extra_lines)
    L += [
        "print(",
        "    (\"ASSEMBLE %s: %d/%d pieces, Box fidelity %d/%d, %d/%d anchors, %d boxes, worst size delta %.4f (%s), missing [%s]\"):format(",
        "        OUT_NAME, placed, #PLACE, boxed, placed, made, #ANCHORS, #BOXES, worst, worstName, table.concat(missing, \",\")",
        "    )",
        ")",
        "print(\"ASSEMBLE \" .. OUT_NAME .. \" \" .. ((placed == #PLACE and made == #ANCHORS and worst < 0.05) and \"PASS\" or \"FAIL\"))",
    ]
    os.makedirs(os.path.dirname(os.path.abspath(out_path)) or ".", exist_ok=True)
    with open(out_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(L) + "\n")
    print(f"EMIT_LUAU {out_path}: {len(layout['placements'])} placements, {len(layout['anchors'])} anchors, "
          f"{len(layout.get('boxes', []))} boxes (layout {digest})")
    return out_path


def utf8_stdout():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
