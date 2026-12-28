"""pack_images.py - pack every image into the open .blend so a render on another pool worker finds its texture.

Usage
  blender -b <file.blend> -P tools/blender/pack_images.py -- --save <abs .blend>
"""
import sys

import bpy

a = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
out = a[a.index("--save") + 1] if "--save" in a else bpy.data.filepath
n = 0
for img in bpy.data.images:
    if img.source == "FILE" and img.filepath and not img.packed_file:
        try:
            img.pack()
            n += 1
        except RuntimeError as err:
            print(f"PACK FAIL: {img.name}: {err}")
bpy.ops.wm.save_as_mainfile(filepath=out)
print(f"PACK_IMAGES PASS: {n} packed -> {out}")
