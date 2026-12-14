"""_bl.py — shared helpers for tools/blender/*.py.

Every tool runs two ways:
  blender -b -P tools/blender/<tool>.py -- <args>       (the owner's Blender 4.5 LTS, background)
  python  tools/blender/<tool>.py -- <args>             (any Python with the `bpy` module)
Arguments after `--` belong to the tool. Written against the 4.5 LTS API and tested with bpy 5.2
headless; every version difference is handled here, not in the tools.
"""
import os
import sys

import bpy

# Name parts a game may refuse in imported library pieces (its content rules live in docs/rules/GAME_RULES.md).
# Empty by default; a game that bans some subjects lists them here (lowercase; a trailing "_" = whole word start).
BLOCKED_NAME_PARTS = ()


def args():
    return sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []


def reset():
    bpy.ops.wm.read_factory_settings(use_empty=True)


def import_any(path):
    p = path.lower()
    before = set(bpy.data.objects)
    if p.endswith((".glb", ".gltf")):
        bpy.ops.import_scene.gltf(filepath=path)
    elif p.endswith(".fbx"):
        bpy.ops.import_scene.fbx(filepath=path)
    elif p.endswith(".obj"):
        if hasattr(bpy.ops.wm, "obj_import"):
            bpy.ops.wm.obj_import(filepath=path)
        else:  # pragma: no cover - pre-3.3 Blender
            bpy.ops.import_scene.obj(filepath=path)
    elif p.endswith(".blend"):
        bpy.ops.wm.open_mainfile(filepath=path)
        return [o for o in bpy.data.objects]
    else:
        raise SystemExit(f"unsupported file type: {path}")
    return [o for o in bpy.data.objects if o not in before]


def meshes(include_ref=False):
    return [o for o in bpy.context.scene.objects if o.type == "MESH"
            and (include_ref or not (o.name.startswith("REF") or o.name.startswith("RV_")))]


def eevee_id():
    items = {i.identifier for i in bpy.types.RenderSettings.bl_rna.properties["engine"].enum_items}
    for e in ("BLENDER_EEVEE_NEXT", "BLENDER_EEVEE"):  # 4.2–4.5 use _NEXT, 5.x renamed it back
        if e in items:
            return e
    return "BLENDER_EEVEE_NEXT"


def set_engine(scene, name):
    """name: eevee | workbench | cycles."""
    want = {"eevee": [eevee_id(), "BLENDER_EEVEE_NEXT", "BLENDER_EEVEE"], "workbench": ["BLENDER_WORKBENCH"],
            "cycles": ["CYCLES"]}[name]
    for w in want:
        try:
            scene.render.engine = w
            return w
        except TypeError:
            continue
    raise SystemExit(f"render engine {name} not available")


def is_blocked_name(name):
    n = name.lower().replace("-", "_").replace(" ", "_") + "_"
    return any(w in n for w in BLOCKED_NAME_PARTS)


def say(ok, label, detail=""):
    tag = "INFO" if ok is None else ("PASS" if ok else "FAIL")
    print(f"{tag}: {label}" + (f" — {detail}" if detail else ""), flush=True)
    return ok is not False


def here():
    return os.path.dirname(os.path.abspath(__file__))
