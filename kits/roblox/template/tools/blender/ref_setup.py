"""ref_setup.py — load the approved reference sheet (asset bible §2.6) as front / side / back reference planes (PB4 §1).

`<ID>_ref_v<n>.json` (bible §2.5); without it the tool stops with `UNSCALED CONCEPT: <why>` (exit 2) and
never measures anything from the sheet itself (no contact-sheet width, no decorative ruler, no R15 inset).

Usage
  blender -b [scene.blend] -P tools/blender/ref_setup.py -- --json assets/source/props/PRP-CRATE/ref/PRP-CRATE_ref_v3.json
          [--out tmp/ref_setup/PRP-CRATE] [--save assets/source/props/PRP-CRATE/PRP-CRATE.blend] [--r15]
  python  tools/blender/ref_setup.py -- --json <file.json> --dry-run        (no bpy needed: prints the plan only)
  blender -b -P tools/blender/ref_setup.py -- --selftest

Exit codes: 0 = planes placed · 1 = bad input (json/sheet/rect) · 2 = UNSCALED CONCEPT (scale not declared/resolved).

Companion json (`<ID>_ref_v<n>.json`, next to the PNG) — the schema this tool consumes:
  {
    "id": "PRP-CRATE",
    "sheet": "PRP-CRATE_ref_v3.png",                     # relative to the json's folder (or absolute)
    "image_size": [1536, 1024],                        # optional; checked against the PNG when present
    "views": {                                         # pixel rects from the TOP-LEFT: [x, y, w, h]
      "front": {"rect": [20, 60, 380, 400], "baseline_y": 445},
      "side":  {"rect": [410, 40, 720, 420], "baseline_y": 445, "facing": "left"},   # facing = where the nose points
      "back":  {"rect": [1180, 60, 340, 400], "baseline_y": 445}
    },
    "scale": {
      "status": "calibrated",                          # anything else => UNSCALED CONCEPT
      "pixels_per_stud": 95.0,                         # OR "marker": {"view": "front", "p0": [x,y], "p1": [x,y], "studs": 1.0}
                                                       # OR views.<v>.silhouette_px + target.studs (silhouette extent / target)
      "target": {"axis": "height", "studs": 4.0, "view": "front",
                 "source": "ASSET_BIBLE.md §4.x PRP-CRATE height 4 studs; approved <date>"}
    }
  }
  `scale.target.studs` > 0 and a non-empty `scale.target.source` are REQUIRED even when pixels_per_stud is given —
  the bible wants the approved dimension and its provenance recorded, not just a number.

What it builds (house convention, PB4 §7 / render_views.py: the asset faces +Y, Z up, base centre at the origin):
  REF_front  image plane whose picture faces +Y (readable from render_views' "front" camera), behind the model at -Y
  REF_back   faces -Y, placed at +Y
  REF_side   facing "left"  => picture faces -X, placed at +X (readable from the "left" camera, nose to screen-left)
             facing "right" => picture faces +X, placed at -X
  Each empty: display size = max(crop w, h) / pixels_per_stud (an image empty's LONGER side equals
  empty_display_size), offset so the declared baseline sits on Z = 0, depth BACK, front side only, unselectable.
  --r15 adds REF_R15, a 2 x 1 x 5.2 stud wire box (PB4 §0 scale reference). Idempotent: re-running updates the
  same objects/images. Crops are written as <out>/<ID>_<view>.png (default out: <repo>/tmp/ref_setup/<ID>, git-ignored).
"""
import json
import math
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
VIEW_NAMES = ("front", "side", "back")
R15_DIMS = (2.0, 1.0, 5.2)  # X width, Y depth, Z height (PB4 §0 "REF_R15 2 x 5.2 x 1")


class Unscaled(Exception):
    """Scale not declared or not resolvable from the companion json (exit 2)."""


class BadInput(Exception):
    """Malformed json / missing sheet / rect outside the image (exit 1)."""


def tool_args():
    return sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []


def say(ok, label, detail=""):
    tag = "INFO" if ok is None else ("PASS" if ok else "FAIL")
    print(f"{tag}: {label}" + (f" — {detail}" if detail else ""), flush=True)
    return ok is not False


# ----------------------------------------------------------------------------------------------- plan (no bpy)

def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def resolve_scale(meta):
    """Return (pixels_per_stud, method, target) or raise Unscaled. Never looks at the image."""
    sc = meta.get("scale")
    if not isinstance(sc, dict):
        raise Unscaled("no 'scale' block in the companion json")
    status = str(sc.get("status", "")).lower()
    if status != "calibrated":
        raise Unscaled(f"scale.status is {sc.get('status')!r}, not 'calibrated'")
    tgt = sc.get("target")
    if not isinstance(tgt, dict) or not _num(tgt.get("studs")) or tgt["studs"] <= 0:
        raise Unscaled("scale.target.studs (the approved dimension) is missing or not > 0")
    if not str(tgt.get("source", "")).strip():
        raise Unscaled("scale.target.source (where the approved dimension comes from) is empty")
    views = meta.get("views") or {}
    ppx = method = None
    if _num(sc.get("pixels_per_stud")):
        if sc["pixels_per_stud"] <= 0:
            raise Unscaled("scale.pixels_per_stud must be > 0")
        ppx, method = float(sc["pixels_per_stud"]), "pixels_per_stud"
    elif isinstance(sc.get("marker"), dict):
        mk = sc["marker"]
        try:
            (x0, y0), (x1, y1), studs = mk["p0"], mk["p1"], float(mk["studs"])
        except (KeyError, TypeError, ValueError):
            raise Unscaled("scale.marker needs p0 [x,y], p1 [x,y] and studs")
        px = math.hypot(float(x1) - float(x0), float(y1) - float(y0))
        if px <= 0 or studs <= 0:
            raise Unscaled("scale.marker bar has zero length or zero studs")
        ppx, method = px / studs, f"marker ({px:.1f} px / {studs:g} studs)"
    else:
        v = tgt.get("view", "front")
        sil = (views.get(v) or {}).get("silhouette_px") if isinstance(views.get(v), dict) else None
        if _num(sil) and sil > 0:
            ppx, method = float(sil) / float(tgt["studs"]), f"silhouette ({sil:g} px in {v} / {tgt['studs']:g} studs)"
    if ppx is None:
        raise Unscaled("no pixels_per_stud, no marker bar and no silhouette_px for the target view")
    # cross-check when a second measurement exists (never fatal: the declared ppx wins, the mismatch is printed)
    v = tgt.get("view", "front")
    sil = (views.get(v) or {}).get("silhouette_px") if isinstance(views.get(v), dict) else None
    if _num(sil) and sil > 0 and not method.startswith("silhouette"):
        alt = float(sil) / float(tgt["studs"])
        if abs(alt - ppx) / ppx > 0.05:
            say(None, "scale cross-check", f"declared {ppx:.2f} px/stud vs silhouette {alt:.2f} px/stud (>5 % apart) — check the json")
    return ppx, method, tgt


def load_meta(json_path):
    if not json_path or not os.path.exists(json_path):
        raise Unscaled(f"no companion json at {json_path!r} (bible §2.5: the sheet is UNSCALED CONCEPT until it exists)")
    try:
        with open(json_path, encoding="utf-8-sig") as fh:
            meta = json.load(fh)
    except ValueError as e:
        raise BadInput(f"{json_path}: invalid JSON ({e})")
    if not isinstance(meta, dict):
        raise BadInput(f"{json_path}: top level must be an object")
    return meta


def plan(json_path, out_dir=None, image_size=None):
    """Everything the bpy part needs, computed without bpy. image_size (w, h) is checked when given."""
    meta = load_meta(json_path)
    ppx, method, tgt = resolve_scale(meta)  # scale first: an unscaled sheet stops here (exit 2) whatever else is wrong
    base = os.path.dirname(os.path.abspath(json_path))
    asset_id = str(meta.get("id") or os.path.basename(json_path).split("_ref_")[0])
    sheet = meta.get("sheet")
    if not sheet:
        raise BadInput("json has no 'sheet' (the PNG file name)")
    sheet = sheet if os.path.isabs(sheet) else os.path.join(base, sheet)
    if not os.path.exists(sheet):
        raise BadInput(f"sheet not found: {sheet}")
    declared = meta.get("image_size")
    if image_size and declared and list(declared) != list(image_size):
        raise BadInput(f"image_size {list(declared)} in the json != PNG {list(image_size)}")
    size_ref = image_size or declared
    views = meta.get("views")
    if not isinstance(views, dict) or not any(v in views for v in VIEW_NAMES):
        raise BadInput("json has no 'views' (front/side/back rects)")
    out_dir = os.path.abspath(out_dir or os.path.join(ROOT, "tmp", "ref_setup", asset_id))
    items = []
    for v in VIEW_NAMES:
        spec = views.get(v)
        if spec is None:
            continue
        try:
            x, y, w, h = [int(round(float(c))) for c in spec["rect"]]
        except (KeyError, TypeError, ValueError):
            raise BadInput(f"views.{v}.rect must be [x, y, w, h]")
        if w <= 0 or h <= 0 or x < 0 or y < 0:
            raise BadInput(f"views.{v}.rect {spec['rect']} is not a positive rect inside the image")
        if size_ref and (x + w > size_ref[0] or y + h > size_ref[1]):
            raise BadInput(f"views.{v}.rect {spec['rect']} runs outside the image {list(size_ref)}")
        baseline = float(spec.get("baseline_y", y + h))
        if not (y <= baseline <= y + h):
            raise BadInput(f"views.{v}.baseline_y {baseline} is outside its rect")
        facing = str(spec.get("facing", "")).lower()
        if v == "side":
            if facing not in ("left", "right"):
                raise BadInput("views.side.facing must be 'left' or 'right' (where the nose points in the panel)")
        size = max(w, h) / ppx
        # image empty: offset is in image-size units; bottom edge sits at origin + offset_y * height
        off_y = -(y + h - baseline) / h
        if v == "front":
            rot, normal, right = (90, 0, 180), (0, 1, 0), (-1, 0, 0)
        elif v == "back":
            rot, normal, right = (90, 0, 0), (0, -1, 0), (1, 0, 0)
        elif facing == "left":   # readable from the -X ("left") camera: nose to screen-left
            rot, normal, right = (90, 0, -90), (-1, 0, 0), (0, -1, 0)
        else:                    # readable from the +X ("right") camera
            rot, normal, right = (90, 0, 90), (1, 0, 0), (0, 1, 0)
        items.append({"view": v, "name": f"REF_{v}", "rect": [x, y, w, h], "baseline_y": baseline, "facing": facing or None,
                      "crop": os.path.join(out_dir, f"{asset_id}_{v}.png"), "display_size": size,
                      "width_studs": w / ppx, "height_studs": h / ppx, "offset": (-0.5, off_y),
                      "rotation_deg": rot, "normal": normal, "right": right})
    backdrop = round(max(i["display_size"] for i in items) + 1.0, 3)
    for i in items:
        n = i["normal"]
        i["location"] = (-n[0] * backdrop, -n[1] * backdrop, 0.0)  # behind the model as seen from its own camera
    return {"id": asset_id, "json": os.path.abspath(json_path), "sheet": os.path.abspath(sheet), "out_dir": out_dir,
            "pixels_per_stud": ppx, "method": method, "target": tgt, "backdrop": backdrop, "views": items}


def print_plan(p):
    say(None, f"ref_setup {p['id']}", f"sheet {p['sheet']}")
    say(None, "scale", f"{p['pixels_per_stud']:.3f} px/stud via {p['method']}; target {p['target'].get('axis', '?')} "
        f"{p['target']['studs']:g} studs — source: {p['target']['source']}")
    for i in p["views"]:
        say(None, i["name"], f"rect {i['rect']} baseline_y {i['baseline_y']:g}"
            + (f" facing {i['facing']}" if i["facing"] else "")
            + f" -> {i['width_studs']:.2f} x {i['height_studs']:.2f} studs, display_size {i['display_size']:.3f}, "
              f"rot {i['rotation_deg']}, loc {tuple(round(c, 2) for c in i['location'])}, offset ({i['offset'][0]}, {i['offset'][1]:.4f}), "
              f"normal {i['normal']}, crop {i['crop']}")


# ----------------------------------------------------------------------------------------------- bpy part

def _crop_and_save(img, rect, path):
    """Crop [x, y, w, h] (top-left pixel coords) out of a loaded bpy image into a new PNG. numpy ships with Blender."""
    import bpy
    import numpy as np
    W, H = img.size
    x, y, w, h = rect
    buf = np.empty(W * H * 4, dtype=np.float32)
    img.pixels.foreach_get(buf)
    rows = buf.reshape(H, W, 4)[H - y - h:H - y, x:x + w]  # bpy rows run bottom-up
    name = os.path.basename(path)
    old = bpy.data.images.get(name)
    if old is not None:
        bpy.data.images.remove(old)
    out = bpy.data.images.new(name, w, h, alpha=True)
    out.pixels.foreach_set(np.ascontiguousarray(rows).ravel())
    os.makedirs(os.path.dirname(path), exist_ok=True)
    out.filepath_raw = path
    out.file_format = "PNG"
    out.save()
    bpy.data.images.remove(out)


def _ensure_empty(name):
    import bpy
    sc = bpy.context.scene
    e = bpy.data.objects.get(name)
    if e is None or e.type != "EMPTY":
        if e is not None:
            bpy.data.objects.remove(e, do_unlink=True)
        e = bpy.data.objects.new(name, None)
    if e.name not in sc.collection.objects:
        sc.collection.objects.link(e)
    return e


def apply(p, r15=False):
    import bpy
    src = bpy.data.images.load(p["sheet"], check_existing=True)
    src.reload()
    W, H = src.size
    if W == 0 or H == 0:
        raise BadInput(f"could not read the sheet {p['sheet']}")
    for i in p["views"]:
        x, y, w, h = i["rect"]
        if x + w > W or y + h > H:
            raise BadInput(f"{i['name']} rect {i['rect']} runs outside the sheet {W}x{H}")
    made = []
    for i in p["views"]:
        _crop_and_save(src, i["rect"], i["crop"])
        img = bpy.data.images.load(i["crop"], check_existing=True)
        img.reload()
        e = _ensure_empty(i["name"])
        e.empty_display_type = "IMAGE"
        e.data = img
        e.empty_display_size = float(i["display_size"])
        e.empty_image_offset = i["offset"]
        e.empty_image_depth = "BACK"
        e.empty_image_side = "FRONT"
        e.use_empty_image_alpha = True
        e.show_in_front = False
        e.rotation_mode = "XYZ"
        e.rotation_euler = tuple(math.radians(a) for a in i["rotation_deg"])
        e.location = i["location"]
        e.hide_render = True
        e.hide_select = True
        made.append(e)
        say(None, f"{i['name']} placed", f"{os.path.basename(i['crop'])} {i['rect'][2]}x{i['rect'][3]}px, {i['display_size']:.3f} studs")
    if r15:
        name = "REF_R15"
        o = bpy.data.objects.get(name)
        if o is None or o.type != "MESH":
            me = bpy.data.meshes.get(name) or bpy.data.meshes.new(name)
            if o is not None:
                bpy.data.objects.remove(o, do_unlink=True)
            o = bpy.data.objects.new(name, me)
            bpy.context.scene.collection.objects.link(o)
        import bmesh
        bm = bmesh.new()
        bmesh.ops.create_cube(bm, size=1.0)
        bm.to_mesh(o.data)
        bm.free()
        o.scale = R15_DIMS
        o.location = (0, 0, R15_DIMS[2] / 2)
        o.rotation_euler = (0, 0, 0)
        o.display_type = "WIRE"
        o.hide_render = True
        o.hide_select = True
        made.append(o)
        say(None, "REF_R15 placed", f"{R15_DIMS[0]} x {R15_DIMS[1]} x {R15_DIMS[2]} studs wire box")
    bpy.context.view_layer.update()
    return made


def run(a):
    def opt(n, d=None):
        return a[a.index(n) + 1] if n in a and a.index(n) + 1 < len(a) else d
    jp = opt("--json")
    if not jp:
        raise BadInput("need --json <ID>_ref_vN.json")
    dry = "--dry-run" in a
    size = None
    if not dry:
        resolve_scale(load_meta(jp))  # exit 2 before touching the image
        import bpy
        img = bpy.data.images.load(_sheet_of(jp), check_existing=True)
        img.reload()
        size = tuple(img.size)
    p = plan(jp, opt("--out"), size)
    print_plan(p)
    if dry:
        say(None, "dry-run", "no bpy work done (planes not created)")
        return 0
    apply(p, r15="--r15" in a)
    save = opt("--save")
    if save:
        import bpy
        os.makedirs(os.path.dirname(os.path.abspath(save)) or ".", exist_ok=True)
        bpy.ops.wm.save_as_mainfile(filepath=os.path.abspath(save))
        say(None, "saved", os.path.abspath(save))
    print(f"REF_SETUP PASS: {len(p['views'])} reference planes for {p['id']} ({p['pixels_per_stud']:.2f} px/stud)", flush=True)
    return 0


def _sheet_of(json_path):
    meta = load_meta(json_path)
    sheet = meta.get("sheet")
    if not sheet:
        raise BadInput("json has no 'sheet' (the PNG file name)")
    sheet = sheet if os.path.isabs(sheet) else os.path.join(os.path.dirname(os.path.abspath(json_path)), sheet)
    if not os.path.exists(sheet):
        raise BadInput(f"sheet not found: {sheet}")
    return sheet


# ----------------------------------------------------------------------------------------------- selftest

def _synthetic_sheet(tmp):
    """600x300 sheet: red front panel, blue side panel, green back panel; a dark 'ground' band under the baseline."""
    import bpy
    import numpy as np
    W, H = 600, 300
    a = np.zeros((H, W, 4), dtype=np.float32)
    a[..., 3] = 1.0
    a[..., :3] = 0.8  # light grey page (rows are bottom-up in bpy)
    rects = {"front": ([10, 20, 180, 240], (1, 0, 0)), "side": ([210, 20, 180, 240], (0, 0, 1)), "back": ([410, 20, 180, 240], (0, 1, 0))}
    baseline = 240  # image row from the top; the 20 px below it inside each rect are "ground"
    for v, (r, col) in rects.items():
        x, y, w, h = r
        a[H - y - h:H - y, x:x + w, :3] = col
        a[H - y - h:H - baseline, x:x + w, :3] = (0.2, 0.2, 0.2)  # ground band (rows baseline..y+h from the top)
    img = bpy.data.images.new("synthetic_sheet", W, H, alpha=True)
    img.pixels.foreach_set(a.ravel())
    path = os.path.join(tmp, "TEST-ID_ref_v1.png")
    img.filepath_raw = path
    img.file_format = "PNG"
    img.save()
    bpy.data.images.remove(img)
    meta = {"id": "TEST-ID", "sheet": "TEST-ID_ref_v1.png", "image_size": [W, H],
            "views": {"front": {"rect": rects["front"][0], "baseline_y": baseline, "silhouette_px": 240},
                      "side": {"rect": rects["side"][0], "baseline_y": baseline, "facing": "left"},
                      "back": {"rect": rects["back"][0], "baseline_y": baseline}},
            "scale": {"status": "calibrated", "pixels_per_stud": 60.0,
                      "target": {"axis": "height", "studs": 4.0, "view": "front", "source": "selftest: synthetic 4-stud target"}}}
    jp = os.path.join(tmp, "TEST-ID_ref_v1.json")
    with open(jp, "w", encoding="utf-8") as fh:
        json.dump(meta, fh, indent=1)
    return jp, meta


def _expect_exit(a, code):
    try:
        got = run(a)
    except Unscaled as e:
        got = 2
        print(f"UNSCALED CONCEPT: {e}", flush=True)
    except BadInput as e:
        got = 1
        print(f"REF_SETUP ERROR: {e}", flush=True)
    return got == code


def selftest():
    import tempfile
    import bpy
    import numpy as np
    from mathutils import Vector
    tmp = tempfile.mkdtemp(prefix="ref_setup_")
    bpy.ops.wm.read_factory_settings(use_empty=True)
    jp, meta = _synthetic_sheet(tmp)
    out = os.path.join(tmp, "crops")
    ok = True
    # positive: plan without bpy, then apply twice (idempotent), with the R15 box
    p = plan(jp, out)
    ok &= say(abs(p["pixels_per_stud"] - 60.0) < 1e-9 and p["method"] == "pixels_per_stud", "selftest scale resolved from pixels_per_stud")
    ok &= say(len(p["views"]) == 3, "selftest plan has 3 views")
    for _ in range(2):
        apply(p, r15=True)
    refs = [o for o in bpy.data.objects if o.name.startswith("REF_")]
    ok &= say(sorted(o.name for o in refs) == ["REF_R15", "REF_back", "REF_front", "REF_side"],
              "selftest exactly 4 REF objects after running twice (idempotent)", ",".join(sorted(o.name for o in refs)))
    exp = {"REF_front": ((0, 1, 0), (-1, 0, 0)), "REF_back": ((0, -1, 0), (1, 0, 0)), "REF_side": ((-1, 0, 0), (0, -1, 0))}
    for name, (n, r) in exp.items():
        e = bpy.data.objects[name]
        m = e.matrix_world.to_3x3()
        gn, gr = m @ Vector((0, 0, 1)), m @ Vector((1, 0, 0))
        ok &= say((gn - Vector(n)).length < 1e-4 and (gr - Vector(r)).length < 1e-4,
                  f"selftest {name} picture faces {n} with image-right {r} (+Y = front, nose to screen-left from the -X camera)",
                  f"normal {tuple(round(c, 3) for c in gn)} right {tuple(round(c, 3) for c in gr)}")
        ok &= say(e.empty_display_type == "IMAGE" and abs(e.empty_display_size - 4.0) < 1e-6,
                  f"selftest {name} is an image empty of 240 px / 60 px-per-stud = 4.0 studs", f"{e.empty_display_size:.4f}")
        ok &= say(abs(e.empty_image_offset[1] - (-20 / 240)) < 1e-6 and abs(e.empty_image_offset[0] + 0.5) < 1e-9,
                  f"selftest {name} offset puts the baseline on Z=0", f"{tuple(round(c, 4) for c in e.empty_image_offset)}")
        ok &= say(e.empty_image_depth == "BACK" and e.empty_image_side == "FRONT" and e.hide_select, f"selftest {name} depth BACK, front side, unselectable")
    # the front plane sits behind the model as seen from the +Y camera, i.e. at -Y
    ok &= say(bpy.data.objects["REF_front"].location.y < 0 < bpy.data.objects["REF_back"].location.y
              and bpy.data.objects["REF_side"].location.x > 0, "selftest planes sit behind the model for their own camera")
    r15 = bpy.data.objects["REF_R15"]
    d = r15.dimensions
    ok &= say(all(abs(d[i] - R15_DIMS[i]) < 1e-4 for i in range(3)) and r15.display_type == "WIRE", "selftest REF_R15 is a 2 x 1 x 5.2 wire box", str(tuple(round(c, 2) for c in d)))
    # crops: size + colour of the centre pixel + the ground band at the bottom
    cols = {"front": (1, 0, 0), "side": (0, 0, 1), "back": (0, 1, 0)}
    for i in p["views"]:
        img = bpy.data.images.load(i["crop"], check_existing=True)
        img.reload()
        w, h = img.size
        buf = np.empty(w * h * 4, dtype=np.float32)
        img.pixels.foreach_get(buf)
        px = buf.reshape(h, w, 4)
        centre, bottom = px[h // 2, w // 2, :3], px[2, w // 2, :3]
        ok &= say((w, h) == (180, 240) and np.allclose(centre, cols[i["view"]], atol=0.02) and np.allclose(bottom, 0.2, atol=0.02),
                  f"selftest crop {os.path.basename(i['crop'])} is 180x240 with the panel colour and the ground band", f"{w}x{h} centre {centre.round(2)} bottom {bottom.round(2)}")
    # mesh_report / render_views must ignore the planes: _bl.meshes() excludes REF*
    sys.path.insert(0, HERE)
    import _bl
    ok &= say(not any(o.name.startswith("REF") for o in _bl.meshes()), "selftest REF_* objects are invisible to _bl.meshes() (mesh_report/render_views skip them)")
    # --save writes a .blend
    blend = os.path.join(tmp, "scene.blend")
    bpy.ops.wm.save_as_mainfile(filepath=blend)
    ok &= say(os.path.exists(blend) and os.path.getsize(blend) > 0, "selftest scene saves with the planes")
    # NEGATIVE controls
    def variant(mutate, name):
        m = json.loads(json.dumps(meta))
        mutate(m)
        q = os.path.join(tmp, f"{name}_ref_v1.json")
        m["sheet"] = os.path.join(tmp, "TEST-ID_ref_v1.png")
        with open(q, "w", encoding="utf-8") as fh:
            json.dump(m, fh)
        return q

    def no_scale(m):
        del m["scale"]

    def unscaled(m):
        m["scale"]["status"] = "unscaled"

    def no_source(m):
        m["scale"]["target"]["source"] = ""

    def no_ppx(m):
        del m["scale"]["pixels_per_stud"]
        m["scale"]["target"]["view"] = "side"  # side has no silhouette_px => unresolved

    def bad_rect(m):
        m["views"]["back"]["rect"] = [500, 20, 180, 240]  # runs past x=600

    def no_facing(m):
        del m["views"]["side"]["facing"]

    bpy.ops.wm.read_factory_settings(use_empty=True)
    ok &= say(_expect_exit(["--json", os.path.join(tmp, "nope_ref_v1.json")], 2), "selftest NEGATIVE: missing json => UNSCALED CONCEPT exit 2")
    ok &= say(_expect_exit(["--json", variant(no_scale, "noscale")], 2), "selftest NEGATIVE: json without scale => UNSCALED CONCEPT exit 2")
    ok &= say(_expect_exit(["--json", variant(unscaled, "unscaled")], 2), "selftest NEGATIVE: status unscaled => exit 2")
    ok &= say(_expect_exit(["--json", variant(no_source, "nosource")], 2), "selftest NEGATIVE: target without source => exit 2")
    ok &= say(_expect_exit(["--json", variant(no_ppx, "noppx")], 2), "selftest NEGATIVE: no ppx/marker/silhouette => exit 2")
    ok &= say(_expect_exit(["--json", variant(bad_rect, "badrect"), "--dry-run"], 1), "selftest NEGATIVE: rect outside the image => exit 1")
    ok &= say(_expect_exit(["--json", variant(no_facing, "nofacing"), "--dry-run"], 1), "selftest NEGATIVE: side view without facing => exit 1")
    ok &= say(not any(o.name.startswith("REF_") for o in bpy.data.objects), "selftest NEGATIVE runs created no planes")
    # the marker + silhouette paths resolve too
    def marker(m):
        del m["scale"]["pixels_per_stud"]
        m["scale"]["marker"] = {"view": "front", "p0": [5, 100], "p1": [5, 160], "studs": 1.0}

    def silhouette(m):
        del m["scale"]["pixels_per_stud"]  # front has silhouette_px 240 and target 4 studs => 60 px/stud

    pm = plan(variant(marker, "marker"), out)
    ok &= say(abs(pm["pixels_per_stud"] - 60.0) < 1e-9 and pm["method"].startswith("marker"), "selftest marker bar 60 px / 1 stud resolves to 60 px/stud")
    ps = plan(variant(silhouette, "sil"), out)
    ok &= say(abs(ps["pixels_per_stud"] - 60.0) < 1e-9 and ps["method"].startswith("silhouette"), "selftest silhouette 240 px / 4 studs resolves to 60 px/stud")
    print(f"REF_SETUP SELFTEST {'PASS' if ok else 'FAIL'} ({tmp})", flush=True)
    return ok


def main():
    a = tool_args()
    if "--selftest" in a:
        return 0 if selftest() else 1
    try:
        return run(a)
    except Unscaled as e:
        print(f"UNSCALED CONCEPT: {e}", flush=True)
        print("REF_SETUP STOP: declare the scale in the companion json (bible §2.5) or model to the brief's target and note "
              "UNSCALED CONCEPT in checklist.md — never measure from the sheet", flush=True)
        return 2
    except BadInput as e:
        print(f"REF_SETUP ERROR: {e}", flush=True)
        return 1


if __name__ == "__main__":
    code = main()
    if code:
        sys.exit(code)
