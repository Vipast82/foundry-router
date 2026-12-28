"""ref_iou.py — measure a built model's front / side / back silhouette against its reference pack.

ADVISORY: never pass --min in a gate. The numbers go to the evidence and the look gate.

Usage
  blender -b <file.blend> -P tools/blender/ref_iou.py -- --json <ID>_ref_vN.json --out <abs dir> [--res 512] [--min 0]
  blender -b -P tools/blender/ref_iou.py -- --selftest
Reads the pack that tools/assets/ref_align.py wrote: json `pack.canvas` (views png with the silhouette in its alpha, the
tile rect per view, pixels-per-stud, ground line). The model (REF*, RV_*, ATT_* ignored) is rasterised orthographically:
  front  camera on +Y  -> screen u = -X (the model's +X is on screen-left)
  back   camera on -Y  -> u = +X
  side   json views.side.facing: left => nose (+Y) on screen-left (u = -Y), right => u = +Y
  v = Z. Each silhouette is placed like the reference tile: bottom on the ground row, bbox centred on x. The grid is
  --res x --res, at the pack's pixels-per-stud (scaled down only when the picture would not fit).
Writes <out>/<ID>_refiou_<view>.png: reference only = red, model only = blue, both = grey.
Prints `REF_IOU <ID> front <f> side <s> back <b>`. Exit 0 unless --min is given and a view is below it (exit 1).
The silhouette rasteriser is copied from ai_mesh_eval.py `raster` (that file is not changed).
"""
import json
import math
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import _bl  # noqa: E402
import bmesh  # noqa: E402
import bpy  # noqa: E402
import numpy as np  # noqa: E402  (Blender ships numpy)

IGNORED = ("REF", "RV_", "ATT_")
VIEWS = ("front", "side", "back")
MARGIN = 4


def tool_args():
    return sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []


def raster(tris2d, res, lo, hi, strict):
    """Copied from ai_mesh_eval.py: per pixel of a res x res grid over [lo,hi]^2, how many triangles cover its centre."""
    grid = np.zeros((res, res), dtype=np.int32)
    span = np.maximum(np.asarray(hi, float) - np.asarray(lo, float), 1e-9)
    pts = (tris2d - np.asarray(lo, float)) / span * res
    tol = 1e-9 if strict else -1e-9
    for a, b, c in pts:
        x0, x1 = max(int(math.floor(min(a[0], b[0], c[0]))), 0), min(int(math.ceil(max(a[0], b[0], c[0]))), res)
        y0, y1 = max(int(math.floor(min(a[1], b[1], c[1]))), 0), min(int(math.ceil(max(a[1], b[1], c[1]))), res)
        if x1 <= x0 or y1 <= y0:
            continue
        d = (b[1] - c[1]) * (a[0] - c[0]) + (c[0] - b[0]) * (a[1] - c[1])
        if abs(d) < 1e-12:
            continue
        xs, ys = np.meshgrid(np.arange(x0, x1) + 0.5, np.arange(y0, y1) + 0.5)
        l1 = ((b[1] - c[1]) * (xs - c[0]) + (c[0] - b[0]) * (ys - c[1])) / d
        l2 = ((c[1] - a[1]) * (xs - c[0]) + (a[0] - c[0]) * (ys - c[1])) / d
        l3 = 1.0 - l1 - l2
        grid[y0:y1, x0:x1] += ((l1 > tol) & (l2 > tol) & (l3 > tol)).astype(np.int32)
    return grid


def model_tris():
    """(N,3,3) world-space triangles of the exported meshes."""
    dg = bpy.context.evaluated_depsgraph_get()
    arrs = []
    for o in _bl.meshes():
        if o.name.startswith(IGNORED):
            continue
        ev = o.evaluated_get(dg)
        me = ev.to_mesh()
        bm = bmesh.new()
        bm.from_mesh(me)
        ev.to_mesh_clear()
        bm.transform(o.matrix_world)
        loops = bm.calc_loop_triangles()
        arrs.append(np.array([[tuple(l.vert.co) for l in t] for t in loops], dtype=np.float64).reshape(-1, 3, 3))
        bm.free()
    if not arrs:
        raise SystemExit("ref_iou: no exported meshes in the scene")
    return np.concatenate(arrs)


def project(t, view, facing):
    """(N,3,2) screen (u, v) coordinates for a view."""
    x, y, z = t[:, :, 0], t[:, :, 1], t[:, :, 2]
    if view == "front":
        u = -x
    elif view == "back":
        u = x
    else:
        u = -y if facing == "left" else y
    return np.stack([u, z], axis=2)


def load_alpha(path):
    img = bpy.data.images.load(path, check_existing=True)
    img.reload()
    w, h = img.size
    buf = np.empty(w * h * 4, dtype=np.float32)
    img.pixels.foreach_get(buf)
    return (buf.reshape(h, w, 4)[::-1, :, 3] > 0.5)  # rows top-down


def place_ref(tile, ppx_ratio, G, ground_row):
    """Resize the tile mask by ppx_ratio (nearest) and place it centred on x, bottom on ground_row, in a GxG grid."""
    h, w = tile.shape
    nh, nw = max(1, round(h * ppx_ratio)), max(1, round(w * ppx_ratio))
    yi = np.minimum((np.arange(nh) / ppx_ratio).astype(int), h - 1)
    xi = np.minimum((np.arange(nw) / ppx_ratio).astype(int), w - 1)
    m = tile[np.ix_(yi, xi)]
    out = np.zeros((G, G), bool)
    dy0, dx0 = ground_row + 1 - nh, (G - nw) // 2
    sy0, sx0 = max(0, -dy0), max(0, -dx0)
    dy0c, dx0c = max(0, dy0), max(0, dx0)
    hh, ww = min(nh - sy0, G - dy0c), min(nw - sx0, G - dx0c)
    out[dy0c:dy0c + hh, dx0c:dx0c + ww] = m[sy0:sy0 + hh, sx0:sx0 + ww]
    return out


def iou(a, b):
    u = np.logical_or(a, b).sum()
    return round(float(np.logical_and(a, b).sum() / u), 4) if u else 0.0


def overlay_png(ref, mod, path):
    px = np.ones((ref.shape[0], ref.shape[1], 4), np.float32)
    px[..., :3] = 0.92
    px[ref & ~mod, :3] = (0.86, 0.16, 0.16)
    px[mod & ~ref, :3] = (0.16, 0.16, 0.86)
    px[ref & mod, :3] = (0.5, 0.5, 0.5)
    name = os.path.basename(path)
    old = bpy.data.images.get(name)
    if old is not None:
        bpy.data.images.remove(old)
    img = bpy.data.images.new(name, ref.shape[1], ref.shape[0], alpha=True)
    img.pixels.foreach_set(np.ascontiguousarray(px[::-1]).ravel())
    os.makedirs(os.path.dirname(path), exist_ok=True)
    img.filepath_raw = path
    img.file_format = "PNG"
    img.save()
    bpy.data.images.remove(img)


def measure(meta, base_dir, out_dir, res=512, tris=None):
    """Return {view: iou}. Writes overlays when out_dir is given."""
    pack = (meta.get("pack") or {}).get("canvas")
    if not pack:
        raise SystemExit("ref_iou: the json has no pack.canvas (run tools/assets/ref_align.py to write the pack)")
    alpha = load_alpha(os.path.join(base_dir, pack["file"]))
    facing = (meta.get("views", {}).get("side") or {}).get("facing", "left")
    t = model_tris() if tris is None else tris
    out = {}
    for v in VIEWS:
        x, y, w, h = pack["views"][v]["rect"]
        tile = alpha[y:y + h, x:x + w]
        p = project(t, v, facing)
        flat = p.reshape(-1, 2)
        mn, mx = flat.min(axis=0), flat.max(axis=0)
        need = max(h, w, (mx[1] - mn[1]) * pack["ppx"], (mx[0] - mn[0]) * pack["ppx"]) + 2 * MARGIN
        ppx = pack["ppx"] * min(1.0, res / need)
        ratio = ppx / pack["ppx"]
        ground = res - 1 - MARGIN
        span = res / ppx
        lo = ((mn[0] + mx[0]) / 2 - span / 2, mn[1] - MARGIN / ppx)
        grid = raster(p, res, lo, (lo[0] + span, lo[1] + span), strict=False) >= 1
        mod = grid[::-1]
        ref = place_ref(tile, ratio, res, ground)
        out[v] = iou(ref, mod)
        if out_dir:
            overlay_png(ref, mod, os.path.join(out_dir, f"{meta.get('id', 'X')}_refiou_{v}.png"))
    return out


def run(a):
    def opt(n, d=None):
        return a[a.index(n) + 1] if n in a and a.index(n) + 1 < len(a) else d
    jp, out_dir = opt("--json"), opt("--out")
    if not jp or not os.path.exists(jp) or not out_dir:
        print("REF_IOU ERROR: need --json <ID>_ref_vN.json and --out <abs dir>", flush=True)
        return 1
    with open(jp, encoding="utf-8-sig") as fh:
        meta = json.load(fh)
    r = measure(meta, os.path.dirname(os.path.abspath(jp)), out_dir, int(opt("--res", 512)))
    print(f"REF_IOU {meta.get('id', '?')} front {r['front']:.3f} side {r['side']:.3f} back {r['back']:.3f}", flush=True)
    mn = float(opt("--min", 0))
    return 1 if mn > 0 and min(r.values()) < mn else 0


def _box_tris(sx, sy, sz):
    """Triangles of an axis-aligned box, base on z=0, centred on x/y."""
    c = [(x * sx / 2, y * sy / 2, z * sz) for x in (-1, 1) for y in (-1, 1) for z in (0, 1)]
    quads = [(0, 1, 3, 2), (4, 5, 7, 6), (0, 1, 5, 4), (2, 3, 7, 6), (0, 2, 6, 4), (1, 3, 7, 5)]
    tris = []
    for q in quads:
        tris.append([c[q[0]], c[q[1]], c[q[2]]])
        tris.append([c[q[0]], c[q[2]], c[q[3]]])
    return np.array(tris, dtype=np.float64)


def selftest():
    import tempfile
    ok = True

    def say(cond, label):
        nonlocal ok
        print(f"{'PASS' if cond else 'FAIL'}: {label}", flush=True)
        ok &= bool(cond)
    tmp = tempfile.mkdtemp(prefix="ref_iou_")
    _bl.reset()
    ppx = 50.0
    dims = {"front": (2.0, 4.0), "side": (1.0, 4.0), "back": (2.0, 4.0)}
    W, H, gap = 330, 230, 10
    canvas = np.zeros((H, W, 4), np.float32)
    layout, x = {}, 10
    for v in VIEWS:
        w, h = int(dims[v][0] * ppx), int(dims[v][1] * ppx)
        canvas[H - 10 - h:H - 10, x:x + w] = (0.6, 0.6, 0.6, 1.0)
        layout[v] = {"rect": [x, H - 10 - h, w, h]}
        x += w + gap
    img = bpy.data.images.new("selftest_views", W, H, alpha=True)
    img.pixels.foreach_set(np.ascontiguousarray(canvas[::-1]).ravel())
    img.filepath_raw = os.path.join(tmp, "T_views_v1.png")
    img.file_format = "PNG"
    img.save()
    meta = {"id": "T", "views": {"side": {"facing": "left"}}, "pack": {"canvas": {"file": "T_views_v1.png", "ppx": ppx, "ground_y": H - 10, "views": layout}}}
    same = measure(meta, tmp, tmp, 256, _box_tris(2.0, 1.0, 4.0))
    say(min(same.values()) >= 0.97, f"a box against its own silhouette = 1.0 in every view {same}")
    wide = measure(meta, tmp, tmp, 256, _box_tris(2.4, 1.2, 4.0))
    say(max(wide.values()) < 0.9, f"NEGATIVE: a box 20 % wider scores < 0.9 {wide}")
    for v in VIEWS:
        say(os.path.exists(os.path.join(tmp, f"T_refiou_{v}.png")), f"overlay written for {v}")
    jp = os.path.join(tmp, "T_ref_v1.json")
    with open(jp, "w", encoding="utf-8") as fh:
        json.dump(meta, fh)
    _bl.reset()
    bpy.ops.mesh.primitive_cube_add(size=1.0, location=(0, 0, 2))
    bpy.context.object.scale = (2.4, 1.2, 4.0)
    bpy.context.view_layer.update()
    say(run(["--json", jp, "--out", os.path.join(tmp, "o"), "--res", "256"]) == 0, "run() is advisory: exit 0 without --min")
    say(run(["--json", jp, "--out", os.path.join(tmp, "o"), "--res", "256", "--min", "0.99"]) == 1, "NEGATIVE: --min 0.99 on the wider box exits 1")
    print(f"REF_IOU SELFTEST {'PASS' if ok else 'FAIL'}", flush=True)
    return ok


def main():
    a = tool_args()
    if "--selftest" in a:
        return 0 if selftest() else 1
    return run(a)


if __name__ == "__main__":
    code = main()
    if code:
        sys.exit(code)
