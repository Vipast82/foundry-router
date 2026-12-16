#!/usr/bin/env python
"""selftest_all.py — run every pipeline tool's --selftest and print one summary.

  python tools/assets/selftest_all.py            # Python tools (Pillow, numpy, ffmpeg needed)
  python tools/assets/selftest_all.py --blender "C:/Program Files/Blender Foundation/Blender 4.5/blender.exe"
                                                 # + the Blender tools in background mode
Each tool runs in its own process; output is kept short (the tool's own PASS/FAIL lines are
printed only when it fails). Exit code 1 if anything fails. Paste the summary into the evidence log.
"""
import argparse
import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
# the kit's tools; a game's own tools with a --selftest are added at the end of each list
PY_TOOLS = ["slot_capture.py", "alpha_check.py", "sprite_pack.py", "contact_sheet.py", "audio_post.py", "listening_sheet.py",
            "ledger.py", "checklist_from_bible.py", "import_batch.py", "whitebg_cut.py", "mask_alpha.py", "ref_align.py",
            "palette_sample.py", "rbxm_ids.py", "prop_clip_json.py", "gen_assetids.py"]
# tools whose selftest prints its own pass line instead of "SELFTEST PASS"
PASS_LINE = {"prop_clip_json.py": "SELFTEST prop_clip_json PASS", "gen_assetids.py": "gen_assetids selftest: PASS"}
BL_TOOLS = ["palette_remap.py", "mesh_report.py", "render_views.py", "export_fbx.py", "ref_setup.py", "calibrate_export.py",
            "r15_fit.py", "export_clip_json.py", "ref_iou.py", "retarget_r15.py"]
# every Blender builder the game adds (tools/blender/build_*.py) runs its --selftest too
BL_DIR = os.path.join(ROOT, "tools", "blender")
if os.path.isdir(BL_DIR):
    BL_TOOLS += sorted(n for n in os.listdir(BL_DIR) if n.startswith("build_") and n.endswith(".py"))

def run(cmd, label, extra_env=None, pass_line="SELFTEST PASS"):
    env = dict(os.environ, **(extra_env or {}))
    p = subprocess.run(cmd, capture_output=True, text=True, env=env, cwd=ROOT)
    out = (p.stdout or "") + (p.stderr or "")
    ok = p.returncode == 0 and pass_line in out
    print(f"{'PASS' if ok else 'FAIL'}: {label}")
    if not ok:
        print("\n".join("    " + l for l in out.strip().splitlines()[-25:]))
    return ok


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--blender", help="path to blender(.exe); omit to skip the Blender tools")
    ap.add_argument("--ffmpeg", help="path to ffmpeg(.exe) if it is not on PATH")
    a = ap.parse_args()
    env = {"FFMPEG": a.ffmpeg} if a.ffmpeg else None
    results = [run([sys.executable, os.path.join(HERE, t), "--selftest"], f"tools/assets/{t}", env,
                   PASS_LINE.get(t, "SELFTEST PASS")) for t in PY_TOOLS]
    results.append(run([sys.executable, os.path.join(HERE, "roblox_cloud.py"), "selftest"], "tools/assets/roblox_cloud.py"))
    if os.path.isfile(os.path.join(ROOT, "tools", "hash_fnv.py")):
        results.append(run([sys.executable, os.path.join(ROOT, "tools", "hash_fnv.py"), "--selftest"], "tools/hash_fnv.py"))
    ps = shutil.which("powershell") or shutil.which("pwsh")
    if ps and os.path.isfile(os.path.join(ROOT, "tools", "hash_fnv.ps1")):
        results.append(run([ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", os.path.join(ROOT, "tools", "hash_fnv.ps1"), "-SelfTest"],
                           "tools/hash_fnv.ps1"))
    lune = shutil.which("lune") or os.path.expanduser("~/.rokit/bin/lune.exe")
    if os.path.exists(lune) and os.path.isfile(os.path.join(ROOT, "tools", "lune", "clip_to_rbxm.luau")):
        results.append(run([lune, "run", os.path.join(ROOT, "tools", "lune", "clip_to_rbxm.luau"), "--", "--selftest"], "tools/lune/clip_to_rbxm.luau (Lune)"))
    else:
        print("INFO: clip_to_rbxm.luau skipped (lune or the file not found)")
    if a.blender:
        for t in BL_TOOLS:
            results.append(run([a.blender, "-b", "--factory-startup", "-P", os.path.join(ROOT, "tools", "blender", t), "--", "--selftest"],
                               f"tools/blender/{t} (Blender)"))
    else:
        print("INFO: Blender tools skipped (pass --blender <path>)")
    n_ok = sum(results)
    print(f"SELFTEST_ALL {'PASS' if all(results) else 'FAIL'}: {n_ok}/{len(results)} tools")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
