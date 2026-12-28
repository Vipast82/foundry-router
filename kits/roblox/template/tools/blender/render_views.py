"""render_views.py — the 8 fixed review views (+ optional close-ups) of the current asset (PB4 §5).

Usage
  blender -b <file.blend> -P tools/blender/render_views.py -- --out assets/source/props/PRP-CRATE/renders --name PRP-CRATE
        [--res 1024] [--elev 0.9] [--engine eevee|workbench] [--closeup Head,Monocle] [--tight] [--under] [--file piece.glb]
  blender -b -P tools/blender/render_views.py -- --selftest

Orientation contract (PB4 §7): the asset faces **+Y** (forward), Z up, base centre at the origin.
So "front" = camera on +Y looking back at the face.
Views: front, back, left, right, top, bottom, q34_front (front-right, above), q34_back (back-left, above).
Framing: orthographic, the bounding box of every non-REF mesh fills ~77 % of the frame; neutral grey
background; a key + fill light are added only if the scene has no lights (and removed afterwards).
--closeup frames each named object alone from the front and from q34_front (--closeup-views a,b,.. picks others).
--spread lays the pieces out on shelves for the whole-set views and frames them tight (kit files whose pieces overlap).
--only A,B keeps just the named objects in the whole-set views; --lineup lays them in one row (X views) and one column (left/right).
--exclude A,B leaves the named objects out of the whole-set views (a huge floor would shrink the props).
Output: <out>/<name>_<view>.png ; prints one line per file and RENDER_VIEWS PASS when all exist.
Then build the contact sheet: python tools/assets/contact_sheet.py <out>/<name>_sheet.png <out>/<name>_*.png --refs <approved concept image>
"""
import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _bl  # noqa: E402
import bpy  # noqa: E402
from mathutils import Vector  # noqa: E402

VIEWS = {"front": (0, 1, 0), "back": (0, -1, 0), "left": (-1, 0, 0), "right": (1, 0, 0), "top": (0, 0, 1),
         "bottom": (0, 0, -1), "q34_front": (0.7, 0.7, 0.45), "q34_back": (-0.7, -0.7, 0.45)}


def bounds(objs):
    pts = [o.matrix_world @ Vector(c) for o in objs for c in o.bound_box]
    lo = Vector([min(p[i] for p in pts) for i in range(3)])
    hi = Vector([max(p[i] for p in pts) for i in range(3)])
    return lo, hi


def look_from(cam, centre, direction, dist):
    d = Vector(direction).normalized()
    cam.location = centre + d * dist
    up = "Y" if abs(d.z) < 0.99 else "Y"
    quat = (centre - cam.location).to_track_quat("-Z", up)
    if abs(d.z) >= 0.99:  # straight down/up: keep the asset's forward (+Y) at the top of the frame
        quat = (centre - cam.location).to_track_quat("-Z", "Y")
    cam.rotation_euler = quat.to_euler()


def render(out_dir, name, res=1024, engine="eevee", closeups=(), exclude=(), closeup_views=("front", "q34_front"),
           spread=False, only=(), lineup=False, elev=None, tight=False, under=False):
    sc = bpy.context.scene
    if elev:  # steeper q34 views (so low dressing is not hidden behind tall walls)
        VIEWS['q34_front'] = (0.7, 0.7, elev)
        VIEWS['q34_back'] = (-0.7, -0.7, elev)
    if "--side-elev" in sys.argv:  # raised front/back/left/right so flat kits show their ground, not only an edge
        se = float(sys.argv[sys.argv.index("--side-elev") + 1])
        for k, v in (("front", (0, 1, se)), ("back", (0, -1, se)), ("left", (-1, 0, se)), ("right", (1, 0, se))):
            VIEWS[k] = v
    try:
        used = _bl.set_engine(sc, engine)
    except SystemExit:
        used = _bl.set_engine(sc, "workbench")
    sc.render.resolution_x = sc.render.resolution_y = res
    sc.render.film_transparent = False
    sc.render.image_settings.file_format = "PNG"
    if sc.world is None:
        sc.world = bpy.data.worlds.new("RV_world")
    sc.world.color = (0.16, 0.17, 0.20)  # dark neutral: silhouettes and light colours both read
    if used == "BLENDER_WORKBENCH":
        sc.display.shading.light = "STUDIO"
        sc.display.shading.color_type = "TEXTURE"
        sc.display.shading.background_type = "WORLD"
    created = []
    if not any(o.type == "LIGHT" for o in sc.objects):
        for nm, rot, energy in (("RV_key", (math.radians(50), 0, math.radians(35)), 3.0),
                                ("RV_fill", (math.radians(60), 0, math.radians(-140)), 1.2),
                                *((("RV_under", (math.radians(120), 0, math.radians(185)), 2.5),) if under else ())):
            ld = bpy.data.lights.new(nm, "SUN")
            ld.energy = energy
            lo = bpy.data.objects.new(nm, ld)
            lo.rotation_euler = rot
            sc.collection.objects.link(lo)
            created.append(lo)
    cd = bpy.data.cameras.get("RV_cam") or bpy.data.cameras.new("RV_cam")
    cd.type = "ORTHO"
    cam = bpy.data.objects.get("RV_cam") or bpy.data.objects.new("RV_cam", cd)
    if cam.name not in sc.collection.objects:
        sc.collection.objects.link(cam)
    sc.camera = cam
    os.makedirs(out_dir, exist_ok=True)
    written = []

    def view_extent(ext, v):
        if v in ("front", "back"):
            return max(ext.x, ext.z)
        if v in ("left", "right"):
            return max(ext.y, ext.z)
        if v in ("top", "bottom"):
            return max(ext.x, ext.y)
        return max(math.hypot(ext.x, ext.y), ext.z * 1.6)

    def shoot(objs, views, tag, tight=False):
        lo, hi = bounds(objs)
        centre = (lo + hi) / 2
        size = max((hi - lo).length, 0.01)
        cd.ortho_scale = size * 1.3
        cd.clip_end = size * 10
        hidden = [o for o in sc.objects if o.type == "MESH" and o not in objs]
        for o in hidden:
            o.hide_render = True
        for v in views:
            if tight:
                cd.ortho_scale = max(view_extent(hi - lo, v), 0.01) * 1.15
            look_from(cam, centre, VIEWS[v], size * 3)
            if tight:  # frame the projected box (the subject fills the frame) instead of the 3D diagonal
                bpy.context.view_layer.update()
                inv = cam.matrix_world.inverted()
                pts = [inv @ (lo.__class__((x, y, z))) for x in (lo.x, hi.x) for y in (lo.y, hi.y) for z in (lo.z, hi.z)]
                cd.ortho_scale = max(max(p.x for p in pts) - min(p.x for p in pts), max(p.y for p in pts) - min(p.y for p in pts)) * 1.08
            path = os.path.join(out_dir, f"{name}_{tag}{v}.png")
            # Blender resolves a relative render.filepath against the drive root (C:\docs\...) on
            # a Windows pool worker, not the cwd; an absolute path lands inside the worktree
            sc.render.filepath = os.path.abspath(path)
            bpy.ops.render.render(write_still=True)
            written.append(path)
            print(f"VIEW {path}", flush=True)
        for o in hidden:
            o.hide_render = False

    skip = set(exclude)
    shown = [o for o in _bl.meshes() if o.name not in skip and (not only or o.name in only)]
    if lineup:
        # render-time layout only (never saved): one clean row along X for the X-facing views, one column
        # along Y for left/right, so no piece hides another in any edge-on view
        saved = {o: o.location.copy() for o in shown}
        gap = 2.0
        sc.render.resolution_y = res // 2

        def row(axis):
            pos = 0.0
            for o in sorted(shown, key=lambda m: m.name):
                lo, hi = bounds([o])
                if axis == 0:
                    o.location += Vector((pos - lo.x, -(lo.y + hi.y) / 2, 0.0))
                    pos += hi.x - lo.x + gap
                else:
                    o.location += Vector((-(lo.x + hi.x) / 2, pos - lo.y, 0.0))
                    pos += hi.y - lo.y + gap
            bpy.context.view_layer.update()
        row(0)
        shoot(shown, [v for v in VIEWS if v not in ("left", "right")], "", tight=True)
        for o, loc in saved.items():
            o.location = loc
        row(1)
        shoot(shown, ["left", "right"], "", tight=True)
        sc.render.resolution_y = res
        for o, loc in saved.items():
            o.location = loc
        bpy.context.view_layer.update()
    elif spread:
        # render-time layout only (never saved): kit pieces share one origin, so lay them out on shelves
        saved = {o: o.location.copy() for o in shown}
        shelf_w, gap, x, y, depth = 36.0, 3.0, 0.0, 0.0, 0.0
        for o in sorted(shown, key=lambda m: m.name):
            lo, hi = bounds([o])
            w, d = hi.x - lo.x, hi.y - lo.y
            if x > 0 and x + w > shelf_w:
                x, y, depth = 0.0, y - depth - gap, 0.0
            o.location += Vector((x - lo.x, y - hi.y, 0.0))
            x += w + gap
            depth = max(depth, d)
        bpy.context.view_layer.update()
        shoot(shown, list(VIEWS), "", tight=True)
        for o, loc in saved.items():
            o.location = loc
        bpy.context.view_layer.update()
    else:
        shoot(shown, list(VIEWS), "")
    for c in closeups:
        o = bpy.data.objects.get(c)
        if o is None:
            raise SystemExit(f"--closeup: no object named {c}")
        shoot([o], list(closeup_views), f"close_{c}_")
    for o in created:
        bpy.data.objects.remove(o, do_unlink=True)
    ok = all(os.path.exists(p) and os.path.getsize(p) > 0 for p in written)
    print(f"RENDER_VIEWS {'PASS' if ok else 'FAIL'}: {len(written)} images ({used}) in {out_dir}", flush=True)
    return ok, written


def selftest():
    import tempfile
    tmp = tempfile.mkdtemp(prefix="render_views_")
    _bl.reset()
    bpy.ops.mesh.primitive_cube_add(size=2, location=(0, 0, 1))
    body = bpy.context.active_object
    body.name = "Body"
    bpy.ops.mesh.primitive_cone_add(radius1=0.4, depth=1.2, location=(0, 1.5, 1.2), rotation=(math.radians(-90), 0, 0))
    bpy.context.active_object.name = "Snout"   # points to +Y = the front
    ok, files = render(tmp, "TEST", res=128, engine="workbench", closeups=["Snout"])
    good = True
    good &= _bl.say(ok and len(files) == 10, "selftest 8 views + 2 close-ups written", str(len(files)))
    # front view: the snout is at the image centre (camera looks down -Y at the +Y tip)
    img = bpy.data.images.load(os.path.join(tmp, "TEST_front.png"))
    w, h = img.size
    px = img.pixels[:]
    centre = px[((h // 2) * w + w // 2) * 4:((h // 2) * w + w // 2) * 4 + 3]
    corner = px[0:3]
    good &= _bl.say(centre != corner, "selftest front view shows the model (centre differs from background)")
    print(f"RENDER_VIEWS SELFTEST {'PASS' if good else 'FAIL'} ({tmp})", flush=True)
    return good


def main():
    a = _bl.args()
    if "--selftest" in a:
        return 0 if selftest() else 1

    def opt(n, d=None):
        return a[a.index(n) + 1] if n in a else d
    if not opt("--out") or not opt("--name"):
        raise SystemExit("need --out <dir> --name <ID>")
    if opt("--file"):
        _bl.reset()
        _bl.import_any(opt("--file"))
    close = [c for c in (opt("--closeup") or "").split(",") if c]
    skip = [c for c in (opt("--exclude") or "").split(",") if c]
    only = [c for c in (opt("--only") or "").split(",") if c]
    cviews = [c for c in (opt("--closeup-views") or "front,q34_front").split(",") if c]
    ok, _ = render(opt("--out"), opt("--name"), int(opt("--res", 1024)), opt("--engine", "eevee"), close, skip, cviews,
                 "--spread" in a, only, "--lineup" in a,
                 elev=float(opt('--elev')) if opt('--elev') else None, tight='--tight' in a, under='--under' in a)
    return 0 if ok else 1


if __name__ == "__main__":
    code = main()
    if code:
        sys.exit(code)
