# {{GAME_NAME}} — Asset environment

The one place for asset sizes, budgets, loudness and the tool paths of this machine. `docs/ASSET_PIPELINE.md` and the playbooks repeat some of these values; when they differ, this file wins. The owner may change any value here; a change is a commit like any other.

## Tool paths

| Tool | Path on the asset machine |
|---|---|
| Blender | (write the full path to `blender.exe` here once; `python tools/assets/selftest_all.py --blender "<path>"` proves the tools) |
| ffmpeg | on PATH, or pass `--ffmpeg <path>` to the audio tools and to `selftest_all.py` |

## 2D sizes

- Icons: author 1024², deliver 256² (items, skills), 128² (status), 64² (minimap). Pack into 1024² sheets (4×4 at 256, 8×8 at 128).
- Badges: 512²; Roblox crops a circle, so keep the art inside the inner 90 % circle.
- Game icon: 512². Thumbnails: 1920×1080.

## Audio

- SFX: mono, ≤ 44.1 kHz, ≤ 3 s, peak −1 dBFS, silence trimmed at −50 dB, Vorbis q5.
- Voice: keeps Media_Gen's −18 LUFS (only clipping fails), trimmed at −45 dB with 40 ms room tone.
- Music: stereo, streamed, loudnorm I −16 LUFS / TP −1.5 / LRA 11.

## 3D budget classes

`mesh_report.py --budget-tris N` takes the class's number. Every mesh also stays at or under 20,000 triangles, one material and four bone influences (`docs/playbooks/PB4_BLENDER.md`).

| Class | Triangles (whole asset) | Examples |
|---|---|---|
| small prop | 1,500 | crate, lamp, pickup |
| large prop | 5,000 | cart, stall, tree |
| character or enemy | 10,000 | a rigged R15 or custom rig |
| boss or hero piece | 20,000 | one per scene |
| environment kit piece | 2,000 | a wall, floor or path tile |

These are starting values: set the game's own numbers here before the first 3D sprint.
