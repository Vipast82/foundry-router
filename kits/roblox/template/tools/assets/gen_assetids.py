#!/usr/bin/env python3
"""gen_assetids.py — generate `src/shared/Config/AssetIds.lua` from the upload record.

Sources, read-only:
  assets/exports/ui192/upload_ids.json    sheets + frames -> imageAssetId (Image twin),
                                          decalAssetId (provenance), pixels, sliceCenter
  assets/exports/ui192/sheets/<sheet>.rects.json   bible id -> [x, y, w, h] inside that sheet
  docs/design/ASSET_LEDGER.md             an id is emitted only when its row says `uploaded`
  assets/models/model_ids.json            3D model record -> `Models` (file under
                                          assets/roblox/, the Rojo-synced ReplicatedStorage.Assets;
                                          in an mcp_push or manual game the snapshot under
                                          assets/models/, the model itself living in the place)

Emitted sections:
  Sheets  sheet bible id          -> "rbxassetid://<image asset id>"
  Rects   atlas bible id          -> { sheet, x, y, w, h }
  Frames  nine-slice frame id     -> { image, w, h, slice = {l,t,r,b}, safe = {...} | omitted }
  Images  plain (un-sliced) id    -> "rbxassetid://<image asset id>"
  Sounds  SFX-* bible id          -> <numeric sound asset id>
  Badges  BDG-* bible id          -> <numeric platform badge id>
  Models  bible id -> { model = "ReplicatedStorage.Assets.<Folder>.<Name>", offset = {x,y,z},
                        faces = { cute, mean }, anims = { <Clip> = url } } (optional keys
                        are omitted when the record does not carry them)

Routing rule: nine-slice art is recorded under
`frames` in upload_ids.json, so a `frames` entry with a non-null `sliceCenter` becomes a `Frames`
entry (nine-slice) and one without a `sliceCenter` becomes an `Images` entry (plain stretch).

Asset-type rule: every emitted sheet/frame/image id is
the upload's Image twin (`imageAssetId`, AssetTypeId 1). A Decal asset (AssetTypeId 13)
renders nothing in ImageLabel.Image/ImageButton.Image, so `decalAssetId` is provenance only
and an entry without `imageAssetId` makes the generator die instead of emitting a dead id.

Models rule: an entry is emitted only when (a) its `file` exists under assets/roblox/
(the project-map mount of ReplicatedStorage.Assets, so the path can never be dead) or, for a game
whose models live in the place (studio_sync mcp_push or manual), as the snapshot under
assets/models/ (the same <Folder>/<id>.rbxm; register_model.luau puts the model at the same
ReplicatedStorage.Assets path in the place), (b) the file stem is
the bible id (Rojo names the instance after the file), and (c) the ledger row says
`in-engine-verified` or `uploaded`. With no record / an empty record the output is byte-identical
to the image-only output (the `Models = {}` comment block is unchanged).
An entry may carry `approved_id`, the latest approved Model asset id the committed .rbxm
must match (a list of ids when the model is built from several uploads, or "rbxm" when the
committed file is itself the approved state). It is record-only, like `pieces`: validated here,
never emitted (a mount audit may read it).

Deterministic by construction: keys sorted, LF endings, no timestamps. `--check` regenerates and
exits 2 when the committed file differs (the drift guard); `--selftest` runs the routing
rule over fake data.

Usage:
  python tools/assets/gen_assetids.py            # write the file
  python tools/assets/gen_assetids.py --check    # fail if the committed file is out of date
  python tools/assets/gen_assetids.py --selftest
"""

import argparse
import io
import json
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
UI192 = os.path.join(ROOT, "assets", "exports", "ui192")
LEDGER = os.path.join(ROOT, "docs", "design", "ASSET_LEDGER.md")
OUT = os.path.join(ROOT, "src", "shared", "Config", "AssetIds.lua")
MODELS_RECORD = os.path.join(ROOT, "assets", "models", "model_ids.json")
ROBLOX_ASSETS = os.path.join(ROOT, "assets", "roblox")  # Rojo: ReplicatedStorage.Assets
MODEL_SNAPSHOTS = os.path.join(ROOT, "assets", "models")  # mcp_push / manual: snapshots of the place's models

# VFX- covers the VFX-TEX-* / VFX-SPR-* particle textures (plain images).
BIBLE_ID_RE = re.compile(r"^(ICO|UI|BDG|SFX|MUS|VO|TWR|EN|CH|PET|BP|GEAR|PRP|ENV|ART|VFX)-[A-Za-z0-9._-]+$")
# ids a 3D model may carry (mirrors Config/Visuals.Categories; BS-/VFX- are models too).
# + NPC-/EL-/COS-. A tier id `TWR-<NAME>_T<n>` resolves to the base ledger row `TWR-<NAME>`.
MODEL_ID_RE = re.compile(r"^(EN|BS|TWR|CH|PET|PRP|ENV|GEAR|VFX|NPC|EL|COS)-[A-Za-z0-9._-]+$")
MODEL_STATUSES = ("in-engine-verified", "uploaded")
TIER_SUFFIX_RE = re.compile(r"_T[0-9]+$")
PIECE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_ .-]*$")
MODEL_CLIP_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
APPROVED_ID_RBXM = "rbxm"  # the committed .rbxm is the approved state (no single upload id)
SHEET_PX = 1024


def die(msg):
    raise SystemExit("gen_assetids: " + msg)


def load_json(path):
    with io.open(path, encoding="utf-8") as fh:
        return json.load(fh)


def ledger_status(path):
    """Bible id -> ledger Status cell, for every row that looks like a bible id."""
    out = {}
    for line in io.open(path, encoding="utf-8"):
        if not line.startswith("| "):
            continue
        cells = line.rstrip("\n").split("|")
        if len(cells) < 6:
            continue
        ident, status = cells[1].strip(), cells[4].strip()
        if BIBLE_ID_RE.match(ident) or MODEL_ID_RE.match(ident):
            out[ident] = status
    return out


def ledger_uploaded(path):
    """Bible ids whose ledger row says `uploaded` (the ledger is the status source of truth)."""
    return set(i for i, status in ledger_status(path).items() if status == "uploaded" and BIBLE_ID_RE.match(i))


def build_models(record, statuses, assets_dir, snapshot_dir=None):
    """the `models` block of assets/models/model_ids.json -> Models entries.

    record = { "<bible id>": { "file": "<Folder>/<id>.rbxm", "offset": [x,y,z]?,
                               "faces": {"cute": <image id>, "mean": <image id>}?,
                               "anims": {"<Clip>": <animation id>}?,
                               "pieces": ["<child model name>", ...]?,
                               "approved_id": <model asset id> | [<id>, <id>, ...] | "rbxm"? } }
                               (pieces, approved_id: record-only, validated here but not emitted:
                               VisualSpec.problems rejects unknown keys)
    `file` is relative to assets/roblox/ (the project-map mount of ReplicatedStorage.Assets); its folders
    become the instance path and its stem must equal the bible id. A missing file, a stem that is
    not the id, a half face pair, a bad offset, a bad approved_id or an unknown key all die (never a
    dead path).
    """
    out = {}
    for ident, entry in sorted((record or {}).items()):
        where = "models[%s]" % ident
        if not MODEL_ID_RE.match(ident):
            die("%s is not a model bible id (EN-/BS-/TWR-/CH-/PET-/PRP-/ENV-/GEAR-/VFX-/NPC-/EL-/COS-)" % where)
        if not isinstance(entry, dict):
            die("%s is not an object" % where)
        unknown = sorted(set(entry) - {"file", "offset", "faces", "anims", "pieces", "note",
                                       "approved_id"})
        if unknown:
            die("%s has unknown key(s): %s" % (where, ", ".join(unknown)))
        rel = entry.get("file")
        if not isinstance(rel, str) or not rel.lower().endswith(".rbxm") or rel.startswith(("/", "\\")):
            die("%s.file must be a relative <Folder>/<id>.rbxm path under assets/roblox/" % where)
        parts = [p for p in re.split(r"[\\/]+", rel) if p]
        if any(p in ("..", ".") for p in parts):
            die("%s.file may not leave assets/roblox/" % where)
        stem = parts[-1][: -len(".rbxm")]
        if stem != ident:
            die("%s.file stem %s must equal the bible id (Rojo names the instance after the file)"
                % (where, stem))
        for folder in parts[:-1]:
            if not re.match(r"^[A-Za-z][A-Za-z0-9_]*$", folder):
                die("%s.file folder %s is not a plain instance name" % (where, folder))
        if not os.path.isfile(os.path.join(assets_dir, *parts)) and not (
                snapshot_dir and os.path.isfile(os.path.join(snapshot_dir, *parts))):
            die("%s.file %s does not exist under assets/roblox/ or, for a game whose models live in "
                "the place, under assets/models/ (commit the .rbxm first)" % (where, rel))
        ledger_id = TIER_SUFFIX_RE.sub("", ident) if ident not in statuses else ident
        status = statuses.get(ledger_id)
        if status not in MODEL_STATUSES:
            die("%s: ledger status of %s is %r, needs one of %s"
                % (where, ledger_id, status, "/".join(MODEL_STATUSES)))
        pieces = entry.get("pieces")
        if pieces is not None:
            if (not isinstance(pieces, list) or not pieces
                    or not all(isinstance(p, str) and PIECE_RE.match(p) for p in pieces)
                    or len(set(pieces)) != len(pieces)):
                die("%s.pieces must be a non-empty list of unique plain child-model names" % where)
        if "approved_id" in entry:
            approved = entry["approved_id"]
            ids = approved if isinstance(approved, list) else [approved]
            if approved != APPROVED_ID_RBXM and (
                    not all(isinstance(v, int) and not isinstance(v, bool) and v > 0 for v in ids)
                    or len(set(ids)) != len(ids)
                    or (isinstance(approved, list) and len(ids) < 2)):
                die('%s.approved_id must be a positive numeric Model asset id, a list of two or '
                    'more unique ids, or "%s"' % (where, APPROVED_ID_RBXM))
        rec = {"model": ".".join(["ReplicatedStorage", "Assets"] + parts[:-1] + [ident])}
        offset = entry.get("offset")
        if offset is not None:
            if (not isinstance(offset, list) or len(offset) != 3
                    or not all(isinstance(v, (int, float)) and v == v and abs(v) != float("inf")
                               for v in offset)):
                die("%s.offset must be [x, y, z] finite numbers" % where)
            rec["offset"] = [float(v) for v in offset]
        faces = entry.get("faces")
        if faces is not None:
            if not isinstance(faces, dict) or sorted(faces) != ["cute", "mean"]:
                die("%s.faces must carry exactly cute + mean" % where)
            rec["faces"] = {}
            for mood in ("cute", "mean"):
                v = faces[mood]
                if not isinstance(v, int) or isinstance(v, bool) or v <= 0:
                    die("%s.faces.%s must be a positive numeric image asset id" % (where, mood))
                rec["faces"][mood] = "rbxassetid://%d" % v
        anims = entry.get("anims")
        if anims is not None:
            if not isinstance(anims, dict) or not anims:
                die("%s.anims must be a non-empty object of <Clip>: <animation id>" % where)
            rec["anims"] = {}
            for clip, v in sorted(anims.items()):
                if not MODEL_CLIP_RE.match(clip):
                    die("%s.anims clip name %r is not a plain name" % (where, clip))
                if not isinstance(v, int) or isinstance(v, bool) or v <= 0:
                    die("%s.anims.%s must be a positive numeric animation asset id" % (where, clip))
                rec["anims"][clip] = "rbxassetid://%d" % v
        out[ident] = rec
    return out


def load_models_record(path=MODELS_RECORD):
    """The 3D model record, or {} when the file is absent (the output is then byte-identical to the image-only output)."""
    if not os.path.exists(path):
        return {}
    data = load_json(path)
    if not isinstance(data, dict) or not isinstance(data.get("models", {}), dict):
        die("%s must be an object with a `models` object" % path)
    return data.get("models", {})


def sheet_rects(ui192_dir, sheets):
    """bible id -> {sheet,x,y,w,h}, from every sheets/<sheet>.rects.json (real layout: the per-sheet
    jsons live in assets/exports/ui192/sheets/, next to the sheet PNGs)."""
    dir_ = os.path.join(ui192_dir, "sheets")
    if not os.path.isdir(dir_):
        die("no sheets dir at %s" % dir_)
    rects = {}
    seen_sheets = set()
    for name in sorted(os.listdir(dir_)):
        if not name.endswith(".rects.json"):
            continue
        data = load_json(os.path.join(dir_, name))
        sheet, size, cell = data["sheet"], int(data["size"]), int(data["cell"])
        if sheet + ".rects.json" != name:
            die("%s declares sheet %s (file name must be <sheet>.rects.json)" % (name, sheet))
        if sheet not in sheets:
            die("%s names unknown sheet %s" % (name, sheet))
        seen_sheets.add(sheet)
        for ident, box in sorted(data["rects"].items()):
            if len(box) != 4:
                die("%s: rect %s is not [x,y,w,h]" % (name, ident))
            x, y, w, h = box
            if ident in rects:
                die("duplicate rect id %s (in %s)" % (ident, name))
            if not (0 <= x and 0 <= y and x + w <= size and y + h <= size):
                die("%s: rect %s (%d,%d,%d,%d) lies outside the %dx%d sheet"
                    % (name, ident, x, y, w, h, size, size))
            if (w, h) != (cell, cell):
                die("%s: rect %s is %dx%d, sheet cell is %d" % (name, ident, w, h, cell))
            rects[ident] = {"sheet": sheet, "x": x, "y": y, "w": w, "h": h}
    # a sheet's rects must match the icon count recorded in upload_ids.json (empty slots excluded)
    for sheet in sheets:
        if sheet not in seen_sheets:
            die("sheet %s has no <sheet>.rects.json" % sheet)
    return rects


def ui_asset_id(entry, ident, where):
    """The Image twin (upload_ids.json `imageAssetId`, AssetTypeId 1) - never the Decal id.

    An ImageLabel whose Image is a Decal asset (AssetTypeId 13, what Open Cloud
    `--type decal` uploads) renders nothing; the Image twin of the same PNG renders, so the
    upload record carries both ids and only the Image one may ever be emitted.
    """
    value = entry.get("imageAssetId")
    if not value:
        die("%s[%s] has no imageAssetId - record the Image (AssetTypeId 1) twin of this "
            "upload; the Decal id does not render in ImageLabel.Image" % (where, ident))
    return int(value)


def split_frames(frames_json):
    """Frames (sliceCenter present -> nine-slice) vs Images (no sliceCenter -> plain stretch)."""
    frames, images = {}, {}
    for ident, entry in sorted(frames_json.items()):
        if not entry.get("decalAssetId"):
            die("frames[%s] has no decalAssetId" % ident)
        px = entry.get("pixels") or [0, 0]
        rec = {
            "image": "rbxassetid://%d" % ui_asset_id(entry, ident, "frames"),
            "w": int(px[0]),
            "h": int(px[1]),
        }
        slice_center = entry.get("sliceCenter")
        if slice_center is None:
            images[ident] = rec["image"]
        else:
            if len(slice_center) != 4:
                die("frames[%s].sliceCenter is not [l,t,r,b]" % ident)
            l, t, r, b = (int(v) for v in slice_center)
            if not (0 <= l < r <= rec["w"] and 0 <= t < b <= rec["h"]):
                die("frames[%s].sliceCenter [%d,%d,%d,%d] is not inside %dx%d"
                    % (ident, l, t, r, b, rec["w"], rec["h"]))
            rec["slice"] = [l, t, r, b]
            safe = entry.get("contentSafeRect") or entry.get("textSafeRect")
            if safe:
                rec["safe"] = [int(v) for v in safe]
            frames[ident] = rec
    return frames, images


def models_live_in_place(root=ROOT):
    """True when game.toml says studio_sync is mcp_push or manual (the models live in the place,
    so assets/models/ snapshots count); a Rojo game, or no readable game.toml, is False."""
    try:
        import tomllib
        with open(os.path.join(root, "game.toml"), "rb") as f:
            sync = str(tomllib.load(f).get("game", {}).get("studio_sync") or "rojo")
    except (OSError, ValueError, ImportError):
        return False
    return sync in ("mcp_push", "manual")


def build(root=ROOT, ui192_dir=UI192, ledger_path=LEDGER, models_record=MODELS_RECORD,
          roblox_assets=ROBLOX_ASSETS, model_snapshots=MODEL_SNAPSHOTS):
    ids = load_json(os.path.join(ui192_dir, "upload_ids.json"))
    statuses = ledger_status(ledger_path)
    uploaded = set(i for i, status in statuses.items() if status == "uploaded" and BIBLE_ID_RE.match(i))

    sheets = {}
    declared = {}
    for name, entry in sorted(ids.get("sheets", {}).items()):
        if not entry.get("decalAssetId"):
            die("sheets[%s] has no decalAssetId" % name)
        px = entry.get("pixels") or [0, 0]
        if px != [SHEET_PX, SHEET_PX]:
            die("sheets[%s] is %dx%d, expected %dx%d" % (name, px[0], px[1], SHEET_PX, SHEET_PX))
        sheets[name] = "rbxassetid://%d" % ui_asset_id(entry, name, "sheets")
        declared[name] = int(entry.get("icons", 0))

    rects = sheet_rects(ui192_dir, sheets)
    frames, images = split_frames(ids.get("frames", {}))

    # A sheet's rect count must equal the icon count upload_ids.json recorded for it.
    counted = {}
    for r in rects.values():
        counted[r["sheet"]] = counted.get(r["sheet"], 0) + 1
    for name in sorted(sheets):
        if declared[name] != counted.get(name, 0):
            die("sheet %s records %s icons but %d rects exist"
                % (name, declared[name], counted.get(name, 0)))

    # Cross-checks: every emitted id must be `uploaded`, and every rect must name a known sheet.
    sounds = {k: int(v) for k, v in sorted(ids.get("sounds", {}).items()) if v}
    badges = {k: int(v) for k, v in sorted(ids.get("badges", {}).items()) if v}
    missing_status = sorted(i for i in list(rects) + list(frames) + list(images) + list(sounds) + list(badges)
                            if i not in uploaded)
    if missing_status:
        die("ledger does not say 'uploaded' for: %s" % ", ".join(missing_status[:8]))
    orphan = sorted({r["sheet"] for r in rects.values()} - set(sheets))
    if orphan:
        die("rects point at unknown sheets: %s" % ", ".join(orphan))
    for ident in list(rects) + list(frames) + list(images):
        # ART- = cards and loading art; VFX-TEX- / VFX-SPR- = particle textures (plain images)
        if not ident.startswith(("ICO-", "UI-", "ART-", "VFX-TEX-", "VFX-SPR-")):
            die("unexpected prefix for an image entry: %s" % ident)

    snaps = model_snapshots if models_live_in_place(root) else None  # a Rojo game: never
    models = build_models(load_models_record(models_record), statuses, roblox_assets, snaps)
    return sheets, rects, frames, images, sounds, badges, models


def _str_map(d):
    return ['        ["%s"] = "%s",' % (k, d[k]) for k in sorted(d)]


def _lua_num(v):
    """A Lua number literal that round-trips: integers without `.0`, others with repr precision."""
    if float(v).is_integer():
        return "%d" % int(v)
    return repr(float(v))


def render_models(models, A):
    """The Models section. EMPTY: the exact empty lines (byte-stable output, --check)."""
    if not models:
        A("    -- 3D models add this section. Empty on purpose: no 3D asset ids yet,")
        A("    -- and a fake entry here would be worse than none (AGENT_RULES).")
        A("    Models = {},")
        return
    A("    -- bible id -> its model under ReplicatedStorage.Assets (assets/roblox/, Rojo-synced),")
    A("    -- `offset` = visual pivot relative to the hitbox root (studs), `faces` = cute/mean face")
    A("    -- textures, `anims` = rig clip -> animation (assets/models/model_ids.json).")
    A("    Models = {")
    for ident in sorted(models):
        m = models[ident]
        parts = ['model = "%s"' % m["model"]]
        if "offset" in m:
            parts.append("offset = { %s }" % ", ".join(_lua_num(v) for v in m["offset"]))
        if "faces" in m:
            parts.append('faces = { cute = "%s", mean = "%s" }' % (m["faces"]["cute"], m["faces"]["mean"]))
        if "anims" in m:
            parts.append("anims = { %s }" % ", ".join('%s = "%s"' % (c, m["anims"][c]) for c in sorted(m["anims"])))
        A('        ["%s"] = { %s },' % (ident, ", ".join(parts)))
    A("    },")


def render(sheets, rects, frames, images, sounds, badges, models=None):
    models = models or {}
    L = []
    A = L.append
    A("--!strict")
    A("-- GENERATED FILE — do not edit by hand. Regenerate with:")
    A("--     python tools/assets/gen_assetids.py")
    A("-- Sources: assets/exports/ui192/upload_ids.json, assets/exports/ui192/sheets/*.rects.json and")
    A("-- docs/design/ASSET_LEDGER.md (only rows whose Status is `uploaded` are emitted).")
    A("-- Every value is a moderation-Approved Roblox asset id. Do NOT hard-code an")
    A("-- Sheets/Frames/Images ids are Image assets (AssetTypeId 1, upload_ids.json")
    A("-- `imageAssetId`): a Decal asset (AssetTypeId 13) renders nothing in ImageLabel.Image.")
    A("-- rbxassetid:// anywhere else in src/ — read it from here (AGENT_RULES: asset ids live in one place).")
    A("--")
    A("-- Counts: %d sheets, %d sheet rects, %d nine-slice frames, %d plain images, %d sounds, %d badges%s."
      % (len(sheets), len(rects), len(frames), len(images), len(sounds), len(badges),
         (", %d models" % len(models)) if models else ""))
    A("-- A sheet is a 1024x1024 atlas; a Rects entry is a crop inside its `sheet` (source pixels).")
    A("-- `slice` is [left, top, right, bottom] in SOURCE pixels (upload_ids.json `sliceCenter`),")
    A("-- i.e. exactly the order Rect.new(l,t,r,b) wants for ImageLabel.SliceCenter.")
    A("")
    A("local AssetIds = {")
    A("    -- sheet bible id -> the atlas image every crop in it is taken from")
    A("    Sheets = {")
    L.extend(_str_map(sheets))
    A("    },")
    A("")
    A("    -- atlas bible id -> its crop inside its sheet (x,y = offset, w,h = size, source px)")
    A("    Rects = {")
    for ident in sorted(rects):
        r = rects[ident]
        A('        ["%s"] = { sheet = "%s", x = %d, y = %d, w = %d, h = %d },'
          % (ident, r["sheet"], r["x"], r["y"], r["w"], r["h"]))
    A("    },")
    A("")
    A("    -- nine-slice frame bible id -> image asset + native size + 9-slice + safe area (src px)")
    A("    Frames = {")
    for ident in sorted(frames):
        f = frames[ident]
        s = f["slice"]
        parts = ['image = "%s"' % f["image"], "w = %d" % f["w"], "h = %d" % f["h"],
                 "slice = {%d, %d, %d, %d}" % (s[0], s[1], s[2], s[3])]
        if f.get("safe"):
            sa = f["safe"]
            parts.append("safe = {%d, %d, %d, %d}" % (sa[0], sa[1], sa[2], sa[3]))
        A('        ["%s"] = { %s },' % (ident, ", ".join(parts)))
    A("    },")
    A("")
    A("    -- plain (un-sliced) image bible id -> its image asset")
    A("    Images = {")
    L.extend(_str_map(images))
    A("    },")
    A("")
    A("    -- numeric asset ids (NOT rbxassetid:// strings)")
    A("    Sounds = {")
    for k in sorted(sounds):
        A('        ["%s"] = %d,' % (k, sounds[k]))
    A("    },")
    A("    Badges = {")
    for k in sorted(badges):
        A('        ["%s"] = %d,' % (k, badges[k]))
    A("    },")
    A("")
    render_models(models, A)
    A("}")
    A("")
    A("return AssetIds")
    return "\n".join(L) + "\n"


def selftest():
    """Routing rule + validators over FAKE data — never over src/shared/Config (AGENT_RULES)."""
    frames_json = {
        "UI-SLICED": {"decalAssetId": 11, "imageAssetId": 111, "pixels": [512, 96],
                      "sliceCenter": [32, 36, 480, 60], "contentSafeRect": [30, 30, 482, 66]},
        "UI-PLAIN": {"decalAssetId": 12, "imageAssetId": 112, "pixels": [1536, 1024],
                     "sliceCenter": None},
    }
    frames, images = split_frames(frames_json)
    assert list(frames) == ["UI-SLICED"], "a sliced frame must land in Frames"
    assert list(images) == ["UI-PLAIN"], "a sliceCenter-less frame must land in Images"
    assert frames["UI-SLICED"]["slice"] == [32, 36, 480, 60], "slice order must stay [l,t,r,b]"
    assert frames["UI-SLICED"]["safe"] == [30, 30, 482, 66], "safe must come from contentSafeRect"
    assert frames["UI-SLICED"]["image"] == "rbxassetid://111", "Frames must use the Image twin"
    assert images["UI-PLAIN"] == "rbxassetid://112", "Images must use the Image twin"
    # negative control: a Decal id alone is never enough - such an entry is rejected, not emitted
    try:
        split_frames({"UI-DECAL-ONLY": {"decalAssetId": 13, "pixels": [8, 8],
                                        "sliceCenter": None}})
        raise AssertionError("selftest: an entry with only a decalAssetId was accepted")
    except SystemExit:
        pass
    # a slice that runs backwards or outside the source must be rejected, not emitted
    for bad, must_reject in (([9, 1, 3, 2], True), ([0, 0, 600, 60], True), ([0, 0, 512, 96], False)):
        try:
            split_frames({"X": {"decalAssetId": 1, "imageAssetId": 1, "pixels": [512, 96],
                                "sliceCenter": bad}})
            rejected = False
        except SystemExit:
            rejected = True
        if rejected != must_reject:
            raise AssertionError("selftest: slice %r reject=%s, expected %s" % (bad, rejected, must_reject))
    text = render({"S": "rbxassetid://1"}, {"I": {"sheet": "S", "x": 0, "y": 0, "w": 2, "h": 2}},
                  frames, images, {"SFX-A": 3}, {"BDG-A": 4})
    assert "Sheets = {" in text and "Rects = {" in text and "Frames = {" in text, "sections missing"
    assert "Models = {}," in text, "the empty Models section must still be emitted"
    assert text.endswith("return AssetIds\n") and "\r" not in text, "must be LF + a plain return"
    selftest_models(text)
    print("gen_assetids selftest: PASS (routing rule, Image-twin rule + Decal-only "
          "rejection, slice order, validators, LF output, 3D models rule, "
          "approved_id record-only)")
    return 0


def selftest_models(empty_text):
    """the models rule over a FAKE record in a temp folder (never over assets/roblox/)."""
    import tempfile
    statuses = {"EN-SLIME": "in-engine-verified", "BS-GOLEM": "uploaded", "EN-BLOB": "concept-approved",
                "TWR-CANNON": "in-engine-verified", "NPC-GUIDE": "in-engine-verified",
                "EL-BOAR": "in-engine-verified", "COS-CLOAK": "uploaded", "PRP-KIT": "in-engine-verified",
                "TWR-NOPE": "model"}
    with tempfile.TemporaryDirectory() as tmp:
        for folder in ("Enemies", "Towers", "Npcs", "Cosmetics", "Props"):
            os.makedirs(os.path.join(tmp, folder))
        for rel in ("Enemies/EN-SLIME.rbxm", "BS-GOLEM.rbxm", "Enemies/EN-BLOB.rbxm", "Enemies/EN-WRONG.rbxm",
                    "Towers/TWR-CANNON_T2.rbxm", "Towers/TWR-NOPE_T1.rbxm", "Towers/TWR-GHOST_T1.rbxm", "Npcs/NPC-GUIDE.rbxm",
                    "Enemies/EL-BOAR.rbxm", "Cosmetics/COS-CLOAK.rbxm", "Props/PRP-KIT.rbxm"):
            with io.open(os.path.join(tmp, *rel.split("/")), "wb") as fh:
                fh.write(b"\x00")
        good = {
            "EN-SLIME": {"file": "Enemies/EN-SLIME.rbxm", "offset": [0, -1.5, 0],
                       "faces": {"cute": 11, "mean": 12}, "anims": {"Walk": 22, "Idle": 21},
                       "note": "fixture"},
            "BS-GOLEM": {"file": "BS-GOLEM.rbxm"},
        }
        models = build_models(good, statuses, tmp)
        assert list(models) == ["BS-GOLEM", "EN-SLIME"], "sorted ids: %r" % list(models)
        assert models["EN-SLIME"]["model"] == "ReplicatedStorage.Assets.Enemies.EN-SLIME", models["EN-SLIME"]
        assert models["BS-GOLEM"] == {"model": "ReplicatedStorage.Assets.BS-GOLEM"}, "root-level file"
        assert models["EN-SLIME"]["offset"] == [0.0, -1.5, 0.0]
        # a game whose models live in the place: the snapshot under assets/models/ counts, at
        # the same instance path; a file in neither folder still dies
        snaps = os.path.join(tmp, "_snapshots")
        os.makedirs(os.path.join(snaps, "Npcs"))
        with io.open(os.path.join(snaps, "Npcs", "NPC-GUIDE.rbxm"), "wb") as fh:
            fh.write(b"\x00")
        empty = os.path.join(tmp, "_none")
        os.makedirs(empty)
        snap = build_models({"NPC-GUIDE": {"file": "Npcs/NPC-GUIDE.rbxm"}}, statuses, empty, snaps)
        assert snap["NPC-GUIDE"]["model"] == "ReplicatedStorage.Assets.Npcs.NPC-GUIDE", snap
        try:
            build_models({"NPC-GUIDE": {"file": "Npcs/NPC-GUIDE.rbxm"}}, statuses, empty)
        except SystemExit:
            pass
        else:
            raise AssertionError("a file in neither folder must die")
        # only a game whose game.toml says mcp_push or manual reads the snapshots
        for sync, want in (("mcp_push", True), ("manual", True), ("rojo", False)):
            with io.open(os.path.join(tmp, "game.toml"), "w", encoding="utf-8") as fh:
                fh.write('[game]\nstudio_sync = "%s"\n' % sync)
            assert models_live_in_place(tmp) is want, sync
        os.remove(os.path.join(tmp, "game.toml"))
        assert models_live_in_place(tmp) is False, "no game.toml: Rojo"
        # NPC-/EL-/COS- prefixes, a tier id resolving to its base ledger row, record-only pieces
        d1 = {
            "TWR-CANNON_T2": {"file": "Towers/TWR-CANNON_T2.rbxm"},
            "NPC-GUIDE": {"file": "Npcs/NPC-GUIDE.rbxm"},
            "EL-BOAR": {"file": "Enemies/EL-BOAR.rbxm"},
            "COS-CLOAK": {"file": "Cosmetics/COS-CLOAK.rbxm"},
            "PRP-KIT": {"file": "Props/PRP-KIT.rbxm", "pieces": ["Bench", "Lamp"]},
        }
        m1 = build_models(d1, statuses, tmp)
        assert sorted(m1) == ["COS-CLOAK", "EL-BOAR", "NPC-GUIDE", "PRP-KIT", "TWR-CANNON_T2"], sorted(m1)
        assert m1["TWR-CANNON_T2"]["model"] == "ReplicatedStorage.Assets.Towers.TWR-CANNON_T2", m1
        assert "pieces" not in m1["PRP-KIT"], "pieces is record-only, never emitted"
        # approved_id (a Model asset id, a list of them, or "rbxm") is record-only too
        d2 = {
            "EN-SLIME": {"file": "Enemies/EN-SLIME.rbxm", "approved_id": 424242424242},
            "PRP-KIT": {"file": "Props/PRP-KIT.rbxm", "pieces": ["Bench", "Lamp"],
                        "approved_id": "rbxm"},
            "COS-CLOAK": {"file": "Cosmetics/COS-CLOAK.rbxm", "approved_id": [515151515151, 616161616161]},
        }
        m2 = build_models(d2, statuses, tmp)
        assert m2["EN-SLIME"] == {"model": "ReplicatedStorage.Assets.Enemies.EN-SLIME"}, m2["EN-SLIME"]
        assert m2["PRP-KIT"] == {"model": "ReplicatedStorage.Assets.Props.PRP-KIT"}, m2["PRP-KIT"]
        assert m2["COS-CLOAK"] == {"model": "ReplicatedStorage.Assets.Cosmetics.COS-CLOAK"}, m2["COS-CLOAK"]
        no_id = {k: {f: v for f, v in e.items() if f != "approved_id"} for k, e in d2.items()}
        text2 = render({}, {}, {}, {}, {}, {}, m2)
        text_no_id = render({}, {}, {}, {}, {}, {}, build_models(no_id, statuses, tmp))
        assert text2 == text_no_id, "approved_id must not change the generated text"
        assert "424242424242" not in text2 and "approved_id" not in text2 and "rbxm" not in text2, text2
        assert "515151515151" not in text2 and "616161616161" not in text2, text2
        assert models["EN-SLIME"]["faces"] == {"cute": "rbxassetid://11", "mean": "rbxassetid://12"}
        assert list(models["EN-SLIME"]["anims"]) == ["Idle", "Walk"], "anims sorted by clip"
        text = render({}, {}, {}, {}, {}, {}, models)
        assert ('["EN-SLIME"] = { model = "ReplicatedStorage.Assets.Enemies.EN-SLIME", offset = { 0, -1.5, 0 }, '
                'faces = { cute = "rbxassetid://11", mean = "rbxassetid://12" }, '
                'anims = { Idle = "rbxassetid://21", Walk = "rbxassetid://22" } },') in text, text
        assert '["BS-GOLEM"] = { model = "ReplicatedStorage.Assets.BS-GOLEM" },' in text, text
        assert "Models = {}," not in text, "a filled Models section replaces the empty one"
        # byte-stability: no record / empty record render exactly the image-only lines
        assert render({}, {}, {}, {}, {}, {}, {}) == render({}, {}, {}, {}, {}, {}), "empty models must not change the text"
        assert build_models({}, statuses, tmp) == {} and build_models(None, statuses, tmp) == {}
        # every rejection: missing file, wrong stem, bad status, half faces, bad offset, bad clip,
        # unknown key, path escape, non-model prefix
        bad_cases = {
            "missing file": {"EN-SLIME": {"file": "Enemies/EN-NOPE.rbxm"}},
            "stem != id": {"EN-SLIME": {"file": "Enemies/EN-WRONG.rbxm"}},
            "status": {"EN-BLOB": {"file": "Enemies/EN-BLOB.rbxm"}},
            "half faces": {"EN-SLIME": {"file": "Enemies/EN-SLIME.rbxm", "faces": {"cute": 1}}},
            "face id": {"EN-SLIME": {"file": "Enemies/EN-SLIME.rbxm", "faces": {"cute": 1, "mean": "2"}}},
            "offset": {"EN-SLIME": {"file": "Enemies/EN-SLIME.rbxm", "offset": [0, 1]}},
            "clip": {"EN-SLIME": {"file": "Enemies/EN-SLIME.rbxm", "anims": {"bad clip": 1}}},
            "empty anims": {"EN-SLIME": {"file": "Enemies/EN-SLIME.rbxm", "anims": {}}},
            "unknown key": {"EN-SLIME": {"file": "Enemies/EN-SLIME.rbxm", "scale": 2}},
            "escape": {"EN-SLIME": {"file": "../EN-SLIME.rbxm"}},
            "prefix": {"ICO-X": {"file": "ICO-X.rbxm"}},
            "not rbxm": {"EN-SLIME": {"file": "Enemies/EN-SLIME.fbx"}},
            "tier of a model-status row": {"TWR-NOPE_T1": {"file": "Towers/TWR-NOPE_T1.rbxm"}},
            "tier without a base row": {"TWR-GHOST_T1": {"file": "Towers/TWR-GHOST_T1.rbxm"}},
            "empty pieces": {"PRP-KIT": {"file": "Props/PRP-KIT.rbxm", "pieces": []}},
            "duplicate pieces": {"PRP-KIT": {"file": "Props/PRP-KIT.rbxm", "pieces": ["A", "A"]}},
            "pieces not a list": {"PRP-KIT": {"file": "Props/PRP-KIT.rbxm", "pieces": "A"}},
        }
        # approved_id is a positive int, a list of two or more unique ones or the word
        # "rbxm", nothing else
        for name, bad in (("string", "424242424242"), ("zero", 0), ("bool", True), ("float", 4242.5),
                          ("null", None), ("wrong word", "RBXM"), ("empty list", []),
                          ("list of one", [424242424242]), ("duplicate list", [7, 7]),
                          ("list with a string", [7, "8"]), ("list with a bool", [7, True]),
                          ("list with rbxm", [7, "rbxm"])):
            bad_cases["approved_id " + name] = {
                "EN-SLIME": {"file": "Enemies/EN-SLIME.rbxm", "approved_id": bad}}
        for name, record in bad_cases.items():
            try:
                build_models(record, statuses, tmp)
                raise AssertionError("selftest: models case %r was accepted" % name)
            except SystemExit:
                pass


def stylua_format(text):
    """Run the repo's own formatter over the generated text so `stylua --check` and `--check` agree.

    stylua reads stdin and writes to stdout; `--stdin-filepath` makes it pick up stylua.toml by
    walking up from that path. Long `Frames` rows therefore wrap exactly the way the repo wants.
    """
    try:
        p = subprocess.run(
            ["stylua", "--stdin-filepath", OUT, "-"],
            input=text, capture_output=True, text=True, encoding="utf-8", cwd=ROOT,
        )
    except FileNotFoundError:
        die("stylua is not on PATH — the generated file must be formatter-clean (AGENT_RULES)")
    if p.returncode != 0:
        die("stylua rejected the generated text: %s" % (p.stderr.strip() or p.stdout.strip()))
    out = p.stdout.replace("\r\n", "\n")
    if not out.endswith("\n"):
        out += "\n"
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="exit 2 if the committed file differs")
    ap.add_argument("--stdout", action="store_true", help="print instead of writing")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return selftest()

    sheets, rects, frames, images, sounds, badges, models = build()
    text = stylua_format(render(sheets, rects, frames, images, sounds, badges, models))

    if a.stdout:
        sys.stdout.write(text)
        return 0
    if a.check:
        have = io.open(OUT, encoding="utf-8", newline="").read() if os.path.exists(OUT) else ""
        if have != text:
            print("FAIL: AssetIds.lua is out of date vs the upload record — run "
                  "python tools/assets/gen_assetids.py")
            return 2
        print("PASS: AssetIds.lua matches the upload record (%d bytes)" % len(text))
        return 0

    with io.open(OUT, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    print("wrote %s (%d bytes, %d sheets, %d rects, %d frames, %d images, %d sounds, %d badges, %d models)"
          % (OUT, len(text), len(sheets), len(rects), len(frames), len(images), len(sounds), len(badges),
             len(models)))
    return 0


if __name__ == "__main__":
    sys.exit(main())


