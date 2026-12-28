# PB3 — 2D images (icons, badges, frames, textures) and audio (SFX, voice, music)

What to make: `docs/design/ASSET_BIBLE.md` (§2 templates, the id's entry, its must-pass list).
Sizes and loudness: `docs/ENVIRONMENT.md` (icons 256, status 128, minimap 64, badges 512, game icon 512, thumbnails 1920×1080).
Every command: `docs/ASSET_PIPELINE.md` §1–§6.

> **The owner decides where 2D art comes from.** New 2D art (icons, textures, decals, portraits, thumbnails, UI art) comes from the owner (for example ChatGPT finals) unless the owner picks Media_Gen for that task. For delivered art, §1–§4 are about *checking and packing* the PNGs. When the owner picks Media_Gen, §2 is the recipe.

> **Tools:** every step below has a self-tested tool in `tools/assets/` (`python tools/assets/<tool>.py --help`). `python tools/assets/selftest_all.py` proves them on a new machine. Use them; do not re-type their logic.

## 1. Per-id folder (create first)
```
assets/source/<category>/<ID>/
  checklist.md   ← python tools/assets/checklist_from_bible.py <ID>   (BEFORE generating)
  prompt.txt     ← prompt, negative, seed, model, size
  gen/           ← raw generations (git-ignored)
  final/         ← the approved delivery file(s) only (committed)
```

## 2. Image generation (Media_Gen `generate_image`; only when the owner picks Media_Gen)
The plan lists `images` under `## Needs`; the coordinator asks the owner first.
1. Call `generate_image` with `library: "game"`, `model: "klein"` (or `"krea"` for a more illustrated look), `aspect_ratio` / `megapixels` for the size, and `style_reference` (an approved image of the set) + `style_strength` to keep a set consistent. Use `edit_image` (1–4 references) to change an existing picture.
2. Fill the bible template (T-ICON, T-BADGE, ...). Replace only the `[BRACKETS]`. Keep the style words as written; they lock the look.
3. Ask for **4 variations per id** (`variations: 4`, 1:1 at 1 MP) in one call. Later, ONE `media_check_job` lists the PNG links. Download them as `gen/<ID>_v<n>.png`.
4. Pick by the checklist: silhouette readable at 64 px, accent colour right, no text, clean background. Regenerate only the failures: change the seed first, the wording second.
5. Background: `transparent_background: true` on the call, or `remove_background` on a finished job. White-background masters go through `whitebg_cut.py`.
6. Downscale with Lanczos to the delivery size. `upscale_image` (x2 / x4) only if a master is too small.

Then the alpha check:
```bat
python tools/assets/alpha_check.py assets\source\icons\<ID>\final\<ID>_256.png
python tools/assets/alpha_check.py --circle assets\source\badges\<ID>\<ID>_512_v1.png
```
- It writes `<name>.check.png` (dark and light tiles; `--circle` adds a red crop ring and a yellow 90 % ring).
- PASS/FAIL per check: size, alpha present, white halo ≤ 3 % of edge pixels, nothing outside the crop circle.
- INFO lines never fail (dark outline anti-aliasing, rim pixels in the outer ring).
- Open the check image with vision. Fringes or halos: re-run the removal or erode alpha by 1 px.

## 3. Sprite sheets (1024², 4×4 at 256 or 8×8 at 128)
```bat
python tools/assets/sprite_pack.py --cell 256 --sheet ItemIcons1 --out assets\exports\ui192\sheets\ItemIcons1.png --sort assets\exports\ui192\ICO-ITEM-*_v1.png
```
- Writes the sheet, `<sheet>.rects.json` (`{sheet, size, cell, rects: {ID: [x, y, w, h]}}`) and `<sheet>.rects.lua`.
- Ids come from the start of each file name. Duplicates, overflow and blurry upscales are refused. Non-square icons are letterboxed, never stretched. `--pad 1` if an icon is shown at a non-native size.
- For a whole approved batch, use `import_batch.py pack` (it calls `sprite_pack`, `alpha_check` and `contact_sheet` and writes the upload manifest).

Luau use, after upload (ids are generated into `Config/AssetIds.lua`):
```lua
local r = AssetIds.Rects["ICO-ITEM-POTION"] -- { sheet = "ItemIcons1", x, y, w, h }
img.Image = AssetIds.Sheets[r.sheet]
img.ImageRectOffset = Vector2.new(r.x, r.y)
img.ImageRectSize = Vector2.new(r.w, r.h)
```
Badges are **single 512² images**. Roblox crops a circle: keep the art inside the inner 90 % circle.

## 4. Contact sheet (one per task; the owner approves this)
```bat
python tools/assets/contact_sheet.py docs\evidence\<task>\contact_sheet.png <img...> --bg checker --title "<task> badges" --refs <approved concept png(s)> --html docs\evidence\<task>\review.html
```
- The PNG is for your vision pass. REF tiles (framed yellow) are the approved concepts, side by side with the deliveries.
- The HTML page is for the owner: Approve / Redo + a note per image, and a **Copy decisions** button so the verdicts come back in one paste.

## 5. Audio (Media_Gen: `generate_sfx`, `generate_speech` / `generate_dialogue`, `generate_bgm` / `generate_music`)
Always `library: "game"`. A task gets these tools only when its plan lists `audio` under `## Needs`.

**Library first (SFX and music):**
1. Search Roblox-authored audio: Studio MCP `search_asset` with the audio type and keywords from the bible line. Keep only results whose creator is **Roblox**. Shortlist ≤ 3 per id with their asset ids and Creator Store links (`https://create.roblox.com/store/asset/<id>`). Put them on the listening sheet.
2. Then CC0 packs from the asset library.
3. Then generation, 1 variation.

Never insert a library sound into the place. Its id goes to the ledger and later `Config/AssetIds.lua`.

**Generation:**
- Media_Gen returns a `job_id`, not a file. Call `media_check_job` ONCE later; it lists the links (FLAC master + levelled `.ogg`). Download the `.ogg` yourself: `curl -L "<url>" -o assets/source/sfx/<ID>/gen/<ID>_v<n>.ogg`.
- Never poll in a loop, retry or probe while a job runs. After a timeout, check `media_list_jobs` before you resubmit.
- Batch per task: queue every gap id first (1 variation; 3 for key sounds), do the library search while they render, then download. All jobs share one GPU queue.
- Tools: SFX, ambiences, one-shots → `generate_sfx`. Loops and background music → `generate_bgm`. Themes and songs → `generate_music`. Never `generate_song_personal`.
- SFX prompt: the bible §2 SFX line with `[SOUND]` filled in, always ending `short, clean, dry, no music, no voice, game sound effect`.

**Post-processing (`tools/assets/audio_post.py`):**
```bat
python tools/assets/audio_post.py assets\source\sfx\<ID>\gen\<ID>_v1.ogg assets\source\sfx\<ID>\<ID>_v1.ogg --kind sfx --dur 0.8-1.5 --wave assets\source\sfx\<ID>\<ID>_v1.png --ffmpeg <ffmpeg.exe from ENVIRONMENT.md>
```
- `sfx`: trim silence (−50 dB), mono 44.1 kHz, short fades (no clicks), peak −1 dBFS, Vorbis q5. It re-measures the OGG and re-encodes once if the encoder overshot.
- `voice`: −45 dB trim with 40 ms room tone kept, mono, fades. The level stays as Media_Gen made it (−18 LUFS); only clipping fails.
- `music`: no trim, stereo, loudnorm I −16 / TP −1.5 / LRA 11. `--loop` reports the seam jump and draws a 2× waveform.
- Every file gets `<out>.json` (duration, peak, rms, checks, PASS/FAIL). The listening sheet reads it.

**Loop check:** listen to the seam by playing the file twice in a row (`ffmpeg -stream_loop 1`). No click at the join = pass.

**Voice:** `generate_speech` per line (`generate_dialogue` for a scene), under 4 s, one file per line, `VO-<SPEAKER>-<nn>.ogg`. Design each speaker once (`voice_description`), `register_voice` the approved take, then use `voice=<name>`. Never register a real person's voice. Never `engine: "breeze"`.

**Listening sheet:**
```bat
python tools/assets/listening_sheet.py docs\evidence\<task>\listening.html <ogg...> --title "<task> sounds" --bible docs/design/ASSET_BIBLE.md [--roblox candidates.csv]
```
One section per id with the bible label, the numbers from each `.json`, Roblox-authored library candidates (other creators are refused), a "none — redo" option and a **Copy picks** button. The owner picks. Keep only the pick in `final/`.

## 6. Upload and register
- Images and audio go up through `tools/assets/roblox_cloud.py` (`ASSET_PIPELINE.md` §4): 2D sheets and images via `upload-batch` (decals, then the Image twins through `import_batch.py register`), audio via `upload --type audio`.
- 2D art needs the owner's approval of the art itself before upload. Free uploads only. Badges: Creator Hub, about 5 free per day.
- Record each id in the generator's source (`assets/exports/ui192/upload_ids.json`) and in the ledger: `python tools/assets/ledger.py set <ID> uploaded --assetid <id>`. Then `python tools/assets/gen_assetids.py`. `src/shared/Config/AssetIds.lua` is generated; never hand-edit it.
