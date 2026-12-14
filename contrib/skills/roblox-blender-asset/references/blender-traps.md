# Blender and import traps

Part of `roblox-blender-asset`. Each trap has cost real sprint time. The runbook (`docs/ASSET_PIPELINE.md`) has the longer story.

| Trap | Fix |
|---|---|
| `export_fbx.py` replaces the open scene with the re-imported FBX. | Run it last. Never `--save` the `.blend` after it. |
| `blender -b <file> -P tool -- args` ignores the file when it comes after `-P`. | Put the `.blend` **before** `-P`. |
| Imported MeshParts carry a 90 degree X rotation in `PivotOffset`. Every placed asset tips over. | Reset `PivotOffset` before `GetBoundingBox` / `PivotTo`. |
| `CollisionFidelity` written from an MCP call is ignored silently. | Use `CreateMeshPartAsync(..., { CollisionFidelity = Box })` and `ApplyMesh`, then restore `TextureID`. |
| A fresh upload takes about a minute before its textures show. | Preload with retries before capturing. |
| On a track bound to a Studio slot, `capture_screenshot` shows you the image but saves nothing, and `tools/capture-window.ps1` captures the workstation's Studio, never the slot. | Frame the camera with `execute_luau`, then save the frame with the slot capture tool the runbook names (one call per view). |
| `tools/guard/run.py` with a quoted executable path breaks the shell parse. | Use `--shell none`. |
| Blender's bundled Python has numpy but no Pillow. | Run Pillow steps (contact sheets, image packing checks) with the system `python`. |
| A mirrored part ends up on the wrong side. | Check sided parts by axis (`+X` / `-X`) against the reference pack before export, not in the look gate. |
| Measuring a concept drawing that has no scale. | Model to the brief's target size and record "unscaled concept" in the checklist. |
| A long-running Blender call on a busy pool. | Use `--bg` and `run.py --wait`; exit 75 means every worker was busy: retry once, then report it. |
