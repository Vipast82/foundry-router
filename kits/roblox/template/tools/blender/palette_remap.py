"""palette_remap.py — recolour library pieces onto OUR palette atlas, one material per mesh (ASSET_PIPELINE §8).

Usage
  # 1) once per asset family: build the atlas PNG from a palette JSON
  blender -b -P tools/blender/palette_remap.py -- --palette tools/blender/palettes/base.json --make-atlas assets/source/palettes/base_atlas.png
  # 2) per piece (or many): remap and save
  blender -b -P tools/blender/palette_remap.py -- --palette tools/blender/palettes/base.json --atlas assets/source/palettes/base_atlas.png
  Library root: env <ENV_PREFIX>_ASSET_LIBRARY or GAME_ASSET_LIBRARY (a folder outside the repo; paths below are examples).
        --in <library>/KenneyNature/tree_oak.glb [--in more...] --out <library>/_work/tree_oak.blend
  blender -b -P tools/blender/palette_remap.py -- --selftest

Palette JSON
  {"family": "base", "grid": 8, "size": 512,
   "swatches": [{"name": "sky_blue", "hex": "#2E6FD8"}, ...]}      (≤ grid×grid swatches, row-major)
How each face's source colour is found (first that works): Principled Base Color (unlinked) →
image texture sampled at the face's mean UV → colour attribute (vertex colour) average.
Each face's UVs collapse to the centre of the NEAREST swatch (CIELAB ΔE76), then the mesh gets
ONE material using the atlas (Closest interpolation — crisp blocks).
Report per mesh: faces mapped / unmapped and every source colour → swatch with its ΔE.
A ΔE > 25 means the palette has nothing close: add a swatch (from the game's approved colours) or
hand-assign — never accept a wrong colour silently. Exit code 1 if any face stays unmapped
or any ΔE > 25 (override with --allow-far after you looked at it).
"""
import json
import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _bl  # noqa: E402
import bpy  # noqa: E402

FAR = 25.0


def hex_rgb(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) / 255.0 for i in (0, 2, 4))


def lin_to_srgb(c):
    return 12.92 * c if c <= 0.0031308 else 1.055 * (c ** (1 / 2.4)) - 0.055


def srgb_to_lin(c):
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def lab(rgb_srgb):
    r, g, b = (srgb_to_lin(max(0.0, min(1.0, c))) for c in rgb_srgb)
    x = (0.4124 * r + 0.3576 * g + 0.1805 * b) / 0.95047
    y = (0.2126 * r + 0.7152 * g + 0.0722 * b) / 1.0
    z = (0.0193 * r + 0.1192 * g + 0.9505 * b) / 1.08883

    def f(t):
        return t ** (1 / 3) if t > 0.008856 else 7.787 * t + 16 / 116
    fx, fy, fz = f(x), f(y), f(z)
    return (116 * fy - 16, 500 * (fx - fy), 200 * (fy - fz))


def load_palette(path):
    p = json.load(open(path, encoding="utf-8"))
    grid = int(p.get("grid", 8))
    sw = p["swatches"]
    if len(sw) > grid * grid:
        raise SystemExit(f"{len(sw)} swatches > grid {grid}x{grid}")
    out = []
    for i, s in enumerate(sw):
        col, row = i % grid, i // grid
        rgb = hex_rgb(s["hex"])
        out.append({"name": s["name"], "rgb": rgb, "lab": lab(rgb), "uv": ((col + 0.5) / grid, 1 - (row + 0.5) / grid)})
    return p, out


def make_atlas(palette_path, out_png):
    p, sw = load_palette(palette_path)
    size, grid = int(p.get("size", 512)), int(p.get("grid", 8))
    img = bpy.data.images.new("atlas_tmp", size, size, alpha=True)
    px = [0.0] * (size * size * 4)
    cell = size // grid
    for i, s in enumerate(sw):
        col, row = i % grid, i // grid
        r, g, b = s["rgb"]  # sRGB values; the image is saved as an 8-bit sRGB PNG
        y0 = size - (row + 1) * cell  # Blender pixel rows start at the bottom
        for y in range(y0, y0 + cell):
            base = (y * size + col * cell) * 4
            for x in range(cell):
                px[base + x * 4: base + x * 4 + 4] = (r, g, b, 1.0)
    img.pixels = px
    img.filepath_raw = out_png
    img.file_format = "PNG"
    os.makedirs(os.path.dirname(os.path.abspath(out_png)), exist_ok=True)
    img.save()
    print(f"PALETTE_ATLAS {out_png}: {len(sw)} swatches, {size}px, grid {grid}", flush=True)


def _principled(mat):
    if not (mat and mat.use_nodes):
        return None
    for n in mat.node_tree.nodes:
        if n.type == "BSDF_PRINCIPLED":
            return n
    return None


def _image_of(bsdf):
    sock = bsdf.inputs.get("Base Color")
    if sock and sock.is_linked:
        n = sock.links[0].from_node
        if n.type == "TEX_IMAGE" and n.image:
            return n.image
    return None


def face_colour(obj, poly, uv_layer, cache):
    """Return an sRGB (r, g, b) tuple or None."""
    mat = obj.material_slots[poly.material_index].material if obj.material_slots else None
    bsdf = _principled(mat)
    if bsdf:
        sock = bsdf.inputs.get("Base Color")
        if sock and not sock.is_linked:
            return tuple(lin_to_srgb(c) for c in sock.default_value[:3])
        img = _image_of(bsdf)
        if img and uv_layer:
            key = img.name
            if key not in cache:
                cache[key] = (img.size[0], img.size[1], list(img.pixels))
            w, h, px = cache[key]
            if w and h:
                us = [uv_layer.data[li].uv for li in poly.loop_indices]
                u = (sum(v.x for v in us) / len(us)) % 1.0
                v = (sum(v.y for v in us) / len(us)) % 1.0
                i = (min(h - 1, int(v * h)) * w + min(w - 1, int(u * w))) * 4
                rgb = px[i:i + 3]
                if img.colorspace_settings.name.lower() not in ("srgb", "s rgb"):
                    rgb = [lin_to_srgb(c) for c in rgb]
                return tuple(rgb)
    attr = obj.data.color_attributes.active_color if hasattr(obj.data, "color_attributes") else None
    if attr is not None and len(attr.data):
        if attr.domain == "CORNER":
            cs = [attr.data[li].color for li in poly.loop_indices]
        else:
            cs = [attr.data[obj.data.loops[li].vertex_index].color for li in poly.loop_indices]
        lin = [sum(c[k] for c in cs) / len(cs) for k in range(3)]
        return tuple(lin_to_srgb(c) for c in lin)
    if mat is not None and hasattr(mat, "diffuse_color"):
        return tuple(lin_to_srgb(c) for c in mat.diffuse_color[:3])
    return None


def atlas_material(family, atlas_png):
    name = f"PaletteAtlas_{family}"
    mat = bpy.data.materials.get(name)
    if mat:
        return mat
    mat = bpy.data.materials.new(name)
    mat.use_nodes = True
    nt = mat.node_tree
    bsdf = next(n for n in nt.nodes if n.type == "BSDF_PRINCIPLED")
    tex = nt.nodes.new("ShaderNodeTexImage")
    tex.interpolation = "Closest"
    if atlas_png:
        tex.image = bpy.data.images.load(atlas_png, check_existing=True)
    nt.links.new(tex.outputs["Color"], bsdf.inputs["Base Color"])
    if "Roughness" in bsdf.inputs:
        bsdf.inputs["Roughness"].default_value = 0.8
    return mat


def remap_object(obj, swatches, mat):
    me = obj.data
    uv_src = me.uv_layers.active
    cache, mapping, unmapped = {}, {}, 0
    targets = []
    for poly in me.polygons:
        c = face_colour(obj, poly, uv_src, cache)
        if c is None:
            unmapped += 1
            targets.append(None)
            continue
        L = lab(c)
        best = min(swatches, key=lambda s: math.dist(L, s["lab"]))
        de = math.dist(L, best["lab"])
        key = "#%02X%02X%02X" % tuple(int(round(max(0, min(1, x)) * 255)) for x in c)
        mapping.setdefault(key, [best["name"], round(de, 1), 0])[2] += 1
        targets.append(best["uv"])
    uv = me.uv_layers.get("PaletteUV") or me.uv_layers.new(name="PaletteUV")
    for poly, t in zip(me.polygons, targets):
        if t is None:
            continue
        for li in poly.loop_indices:
            uv.data[li].uv = t
    uv.active = True
    uv.active_render = True
    for layer in [l for l in me.uv_layers if l.name != "PaletteUV"]:
        me.uv_layers.remove(layer)
    me.materials.clear()
    me.materials.append(mat)
    for poly in me.polygons:
        poly.material_index = 0
    return mapping, unmapped


def run(palette, atlas, inputs, out, allow_far=False):
    p, sw = load_palette(palette)
    _bl.reset()
    for f in inputs:
        _bl.import_any(f)
    mat = atlas_material(p.get("family", "palette"), atlas)
    ok = True
    for obj in _bl.meshes():
        mapping, unmapped = remap_object(obj, sw, mat)
        far = {k: v for k, v in mapping.items() if v[1] > FAR}
        print(f"MESH {obj.name}: faces={len(obj.data.polygons)} unmapped={unmapped} colours={len(mapping)}", flush=True)
        for k, (name, de, n) in sorted(mapping.items(), key=lambda kv: -kv[1][2]):
            print(f"   {k} -> {name:22} dE={de:5.1f} faces={n}{'  <-- FAR: add a swatch or hand-assign' if de > FAR else ''}", flush=True)
        ok &= _bl.say(unmapped == 0, f"{obj.name} every face mapped", f"unmapped={unmapped}")
        ok &= _bl.say(not far or allow_far, f"{obj.name} no colour further than dE {FAR:.0f}", f"far={list(far)}")
        ok &= _bl.say(len(obj.data.materials) == 1, f"{obj.name} one material")
    if out:
        os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
        if out.lower().endswith(".blend"):
            bpy.ops.wm.save_as_mainfile(filepath=out)
        else:
            bpy.ops.export_scene.gltf(filepath=out, export_format="GLB")
    print(f"PALETTE_REMAP {'PASS' if ok else 'FAIL'} -> {out}", flush=True)
    return ok


def selftest():
    import tempfile
    tmp = tempfile.mkdtemp(prefix="palette_")
    pal = os.path.join(tmp, "pal.json")
    json.dump({"family": "test", "grid": 4, "size": 64, "swatches": [
        {"name": "sky_blue", "hex": "#2E6FD8"}, {"name": "warm_orange", "hex": "#FF7A1A"},
        {"name": "lawn_green", "hex": "#4CAF50"}, {"name": "grill_black", "hex": "#2B2B2B"}]}, open(pal, "w"))
    atlas = os.path.join(tmp, "atlas.png")
    make_atlas(pal, atlas)
    # source piece: a cube with two materials (near-orange and near-green) + a pink one (far)
    _bl.reset()
    bpy.ops.mesh.primitive_cube_add()
    cube = bpy.context.active_object
    cube.name = "piece"
    for nm, srgb in (("orange", (0.98, 0.45, 0.12)), ("green", (0.30, 0.70, 0.30)), ("pink", (1.0, 0.4, 0.9))):
        m = bpy.data.materials.new(nm)
        m.use_nodes = True
        _principled(m).inputs["Base Color"].default_value = tuple(srgb_to_lin(c) for c in srgb) + (1.0,)
        cube.data.materials.append(m)
    for i, poly in enumerate(cube.data.polygons):
        poly.material_index = 0 if i < 3 else (1 if i < 5 else 2)
    src = os.path.join(tmp, "piece.glb")
    bpy.ops.export_scene.gltf(filepath=src, export_format="GLB")
    out = os.path.join(tmp, "piece_remapped.blend")
    strict = run(pal, atlas, [src], out)
    relaxed = run(pal, atlas, [src], out, allow_far=True)
    obj = bpy.data.objects["piece"]
    uvs = {tuple(round(x, 3) for x in obj.data.uv_layers["PaletteUV"].data[poly.loop_indices[0]].uv) for poly in obj.data.polygons}
    ok = True
    ok &= _bl.say(os.path.exists(atlas), "selftest atlas PNG written")
    ok &= _bl.say(not strict, "selftest pink face (no close swatch) fails without --allow-far")
    ok &= _bl.say(relaxed, "selftest passes with --allow-far")
    ok &= _bl.say(len(obj.data.materials) == 1 and obj.data.materials[0].name.startswith("PaletteAtlas_"), "selftest one atlas material")
    ok &= _bl.say((0.375, 0.875) in uvs and (0.625, 0.875) in uvs, "selftest orange->swatch 1 and green->swatch 2 UV centres", str(sorted(uvs)))
    ok &= _bl.say(os.path.exists(out), "selftest .blend saved")
    # textured piece (Kenney-style colormap): a 2-face plane, left half orange texels, right half green
    _bl.reset()
    img = bpy.data.images.new("colormap", 2, 1)
    img.pixels = [0.98, 0.45, 0.12, 1.0, 0.30, 0.70, 0.30, 1.0]
    img.filepath_raw = os.path.join(tmp, "colormap.png")
    img.file_format = "PNG"
    img.save()
    bpy.ops.mesh.primitive_grid_add(x_subdivisions=2, y_subdivisions=1, size=2)
    plane = bpy.context.active_object
    plane.name = "textured"
    m = bpy.data.materials.new("tex")
    m.use_nodes = True
    t = m.node_tree.nodes.new("ShaderNodeTexImage")
    t.image = bpy.data.images.load(os.path.join(tmp, "colormap.png"))
    m.node_tree.links.new(t.outputs["Color"], _principled(m).inputs["Base Color"])
    plane.data.materials.append(m)
    uvl = plane.data.uv_layers.active
    for poly in plane.data.polygons:
        cx = sum(plane.data.vertices[plane.data.loops[li].vertex_index].co.x for li in poly.loop_indices) / poly.loop_total
        for li in poly.loop_indices:
            uvl.data[li].uv = (0.25 if cx < 0 else 0.75, 0.5)
    src2 = os.path.join(tmp, "textured.glb")
    bpy.ops.export_scene.gltf(filepath=src2, export_format="GLB")
    tex_ok = run(pal, atlas, [src2], os.path.join(tmp, "textured.blend"))
    o2 = bpy.data.objects["textured"]
    names = sorted({tuple(round(x, 3) for x in o2.data.uv_layers["PaletteUV"].data[pp.loop_indices[0]].uv) for pp in o2.data.polygons})
    ok &= _bl.say(tex_ok and names == [(0.375, 0.875), (0.625, 0.875)], "selftest texture-sampled faces map to orange + green", str(names))
    a_img = bpy.data.images.load(atlas)
    w = a_img.size[0]
    px = list(a_img.pixels)
    top_left = px[((w - 1) * w + 0) * 4:((w - 1) * w + 0) * 4 + 3]
    ok &= _bl.say(abs(top_left[0] - 0x2E / 255) < 0.02 and abs(top_left[2] - 0xD8 / 255) < 0.02, "selftest atlas swatch 0 is sky blue at top-left", str([round(c, 3) for c in top_left]))
    print(f"PALETTE_REMAP SELFTEST {'PASS' if ok else 'FAIL'} ({tmp})", flush=True)
    return ok


def main():
    a = _bl.args()
    if "--selftest" in a:
        return 0 if selftest() else 1

    def opt(name, many=False):
        vals = [a[i + 1] for i, x in enumerate(a) if x == name and i + 1 < len(a)]
        return vals if many else (vals[0] if vals else None)
    pal = opt("--palette")
    if not pal:
        raise SystemExit("need --palette <json>")
    if opt("--make-atlas"):
        make_atlas(pal, opt("--make-atlas"))
        return 0
    ins = opt("--in", many=True)
    if not ins:
        raise SystemExit("need --in <file> (repeatable) and --out <file.blend|.glb>")
    return 0 if run(pal, opt("--atlas"), ins, opt("--out"), "--allow-far" in a) else 1


if __name__ == "__main__":
    code = main()
    if code:
        sys.exit(code)
