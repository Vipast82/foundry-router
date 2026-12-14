#!/usr/bin/env python
"""import_batch.py — pack an approved 2D icon batch into sprite sheets, then register the upload.

One repeatable command per side of the Roblox upload. Python 3.10+, Pillow, numpy. Reuses sprite_pack.py, alpha_check.py,
contact_sheet.py, ledger.py and gen_assetids.py; it never talks to Roblox and never reads a key.

A batch is one JSON file (committed next to the pending rect files):
  {"sprint": "T-IMP4", "userId": 123456,
   "sheets": [{"sheet": "T-IMP4_ITEMS_1", "displayName": "GAME_IMP4_ITEMS_1", "cell": 256,
               "ids": ["ICO-ITEM-...", ...]}, ...],          # cell order = list order
   "images": [{"id": "UI-SIGN-WELCOME", "displayName": "GAME_IMP5_UI-SIGN-WELCOME", "size": [512, 256]}],
                                     # optional: non-square art uploaded whole (upload_ids `frames`
                                     # without sliceCenter -> Config/AssetIds.Images, a plain image)
   "deferred": ["ICO-ITEM-SHIELD", ...],       # ledger rows that are deferred-post-launch
   "deferredNote": "why they move to uploaded anyway"}

Commands (run from the repo root)
  pack <batch.json> [--expected DIR]
      For every id: assets/exports/ui192/<ID>_v1.png must be cell x cell RGBA with transparent
      corners; alpha_check (halo/alpha) is run and quoted (a FAIL is flagged, still packed).
      Packs each sheet into assets/exports/ui192/sheets/<sheet>.png (sprite_pack, list order) and
      keeps its .rects.json/.rects.lua in the batch folder (NOT in sheets/: gen_assetids reads every
      sheets/*.rects.json and dies on a sheet upload_ids.json does not know yet). Then RECT_CHECK,
      PIXEL_MATCH (alpha-0 pixels normalized to 0,0,0,0 — the new exports keep colour under alpha
      0, the packed sheet does not), a TAMPER control (two swapped cells MUST fail), a repack
      sha256 determinism check, an optional compare against reference sheets (--expected), the
      contact sheet + review page (sheets/<sprint>_contact.png / _review.html), a 64/128 px
      readability montage on dark + light (tmp/<sprint>/readability.png, not committed), the
      upload manifest (<batch dir>/upload_manifest.json, the roblox_cloud.py upload-batch shape)
      and <batch dir>/pack_report.json (sha256 per sheet, alpha results).
  register <batch.json> --uploads OUT.json [--twins TWINS.json] [--dry-run]
      After `roblox_cloud.py upload-batch --manifest <batch dir>/upload_manifest.json --out OUT.json`.
      OUT.json maps displayName -> {assetId, moderation, state, ...} (the Decal). The Image twin
      (AssetTypeId 1, the only id that renders in an ImageLabel) comes from
      OUT.json[name].imageAssetId or TWINS.json {displayName|sheet: imageAssetId}; a sheet without
      one stops the run. How to read a twin: in Studio,
      InsertService:LoadAsset(<decal id>) and read the Decal's Texture ("rbxassetid://<image id>"). Checks: every sheet uploaded + moderation Approved; the sheet PNG still has
      the packed sha256; every id has a ledger row (concept-approved, or deferred-post-launch when
      listed in "deferred"). Then: upload_ids.json gains sheets[<sheet>] + rects[<sheet>]
      (add-only, refuses to overwrite), the rect files move into sheets/, every ledger row goes to
      `uploaded` with the sheet's Image id, and gen_assetids.py regenerates + --checks
      src/shared/Config/AssetIds.lua. --dry-run validates and prints the plan, writes nothing.
  --selftest
      Both commands end to end on a fake tree in a temp dir (no repo file is touched).
"""
import argparse
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile

import numpy as np
from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, HERE)

import alpha_check  # noqa: E402
import contact_sheet  # noqa: E402
import gen_assetids  # noqa: E402
import ledger  # noqa: E402
import sprite_pack  # noqa: E402


def _game_name():
    """The game's display name from game.toml (upload descriptions); a plain fallback when unreadable."""
    try:
        sys.path.insert(0, os.path.dirname(HERE))
        import game_config

        return str(game_config.game(ROOT).get("name") or "Game")
    except Exception:  # noqa: BLE001 - a missing or unrendered game.toml must not stop the tool
        return "Game"


GAME_NAME = _game_name()

SHEET_PX = 1024


def die(msg):
    raise SystemExit("import_batch: " + msg)


class Tree:
    """The repo paths one run reads and writes (a temp copy in --selftest)."""

    def __init__(self, root):
        self.root = root
        self.ui192 = os.path.join(root, "assets", "exports", "ui192")
        self.sheets = os.path.join(self.ui192, "sheets")
        self.ledger = os.path.join(root, "docs", "design", "ASSET_LEDGER.md")
        self.upload_ids = os.path.join(self.ui192, "upload_ids.json")

    def rel(self, path):
        return os.path.relpath(path, self.root).replace(os.sep, "/")

    def export(self, ident):
        return os.path.join(self.ui192, ident + "_v1.png")


def load_json(path):
    with io.open(path, encoding="utf-8") as fh:
        return json.load(fh)


def write_json(path, data, indent=2):
    with io.open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(data, indent=indent, ensure_ascii=False) + "\n")


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        h.update(fh.read())
    return h.hexdigest()


def load_batch(path):
    batch = load_json(path)
    for key in ("sprint", "sheets"):
        if key not in batch:
            die("%s has no %r" % (path, key))
    seen = set()
    for s in batch["sheets"]:
        cell = int(s.get("cell", 256))
        if SHEET_PX % cell:
            die("sheet %s: cell %d does not divide %d" % (s["sheet"], cell, SHEET_PX))
        if len(s["ids"]) > (SHEET_PX // cell) ** 2:
            die("sheet %s: %d ids > %d slots" % (s["sheet"], len(s["ids"]), (SHEET_PX // cell) ** 2))
        for ident in s["ids"]:
            if ident in seen:
                die("id %s is listed twice" % ident)
            seen.add(ident)
    for img in batch.get("images", []):
        if img["id"] in seen:
            die("id %s is listed twice" % img["id"])
        if len(img.get("size", [])) != 2:
            die("image %s needs size [w, h]" % img["id"])
        seen.add(img["id"])
    for ident in batch.get("deferred", []):
        if ident not in seen:
            die("deferred id %s is not in any sheet or image" % ident)
    batch["_dir"] = os.path.dirname(os.path.abspath(path))
    return batch


def all_ids(batch):
    return [i for s in batch["sheets"] for i in s["ids"]] + [img["id"] for img in batch.get("images", [])]


def normalized(rgba):
    """RGBA uint8 array with every alpha-0 pixel set to (0,0,0,0) (colour under alpha 0 is not art)."""
    a = np.asarray(rgba.convert("RGBA")).copy()
    a[a[:, :, 3] == 0] = 0
    return a


# ---------------------------------------------------------------------------------------- pack

def check_export(path, cell):
    """(ok, lines) for one delivery PNG: size, RGBA, transparent corners + alpha_check results.
    `cell` is a square cell side, or [w, h] for an image uploaded whole."""
    lines = []
    im = Image.open(path)
    ok = True
    want = tuple(cell) if isinstance(cell, (list, tuple)) else (cell, cell)
    if im.size != want or im.mode != "RGBA":
        ok = False
        lines.append("FAIL size/mode %dx%d %s (want %dx%d RGBA)" % (im.size[0], im.size[1], im.mode, want[0], want[1]))
    a = np.asarray(im.convert("RGBA"))
    corners = [int(a[0, 0, 3]), int(a[0, -1, 3]), int(a[-1, 0, 3]), int(a[-1, -1, 3])]
    if max(corners) != 0:
        ok = False
        lines.append("FAIL corners not transparent %r" % corners)
    res, _ = alpha_check.analyse(path)
    flagged = False
    for name, good, detail in res:
        if good is False:
            flagged = True
            lines.append("FLAG alpha_check %s — %s" % (name, detail))
    return ok, flagged, lines


def rect_problems(rects, cell):
    out = []
    boxes = list(rects.items())
    for ident, (x, y, w, h) in boxes:
        if (w, h) != (cell, cell):
            out.append("%s is %dx%d, cell %d" % (ident, w, h, cell))
        if x < 0 or y < 0 or x + w > SHEET_PX or y + h > SHEET_PX:
            out.append("%s lies outside the sheet" % ident)
    for i in range(len(boxes)):
        for j in range(i + 1, len(boxes)):
            (ia, (ax, ay, aw, ah)), (ib, (bx, by, bw, bh)) = boxes[i], boxes[j]
            if not (ax + aw <= bx or bx + bw <= ax or ay + ah <= by or by + bh <= ay):
                out.append("%s and %s overlap" % (ia, ib))
    return out


def pixel_mismatches(sheet_png, rects, files_by_id):
    sheet = Image.open(sheet_png).convert("RGBA")
    bad = []
    for ident, (x, y, w, h) in rects.items():
        cell = normalized(sheet.crop((x, y, x + w, y + h)))
        src = normalized(Image.open(files_by_id[ident]))
        if cell.shape != src.shape or not np.array_equal(cell, src):
            bad.append(ident)
    return bad


def tamper_control(sheet_png, rects, files_by_id):
    """Swap the first two cells in memory: the pixel check MUST report both. True = control works."""
    ids = list(rects)
    if len(ids) < 2:
        return True
    sheet = Image.open(sheet_png).convert("RGBA")
    (xa, ya, w, h), (xb, yb, _, _) = rects[ids[0]], rects[ids[1]]
    ca, cb = sheet.crop((xa, ya, xa + w, ya + h)), sheet.crop((xb, yb, xb + w, yb + h))
    sheet.paste(cb, (xa, ya))
    sheet.paste(ca, (xb, yb))
    tmp = tempfile.mkdtemp(prefix="import_batch_tamper_")
    try:
        p = os.path.join(tmp, "tampered.png")
        sheet.save(p)
        bad = pixel_mismatches(p, {ids[0]: rects[ids[0]], ids[1]: rects[ids[1]]}, files_by_id)
        return set(bad) == {ids[0], ids[1]}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def readability_montage(out, files, title):
    """Every icon at 64 and 128 px on a dark and a light HUD tile (for the vision pass)."""
    from PIL import ImageDraw
    sizes, pad, label = (64, 128), 8, 14
    col_w = sum(sizes) * 2 + pad * 5
    row_h = max(sizes) + pad * 2 + label
    sheet = Image.new("RGB", (col_w * 2, 30 + row_h * ((len(files) + 1) // 2)), (60, 60, 66))
    d = ImageDraw.Draw(sheet)
    d.text((8, 8), title, fill=(240, 240, 240))
    for i, f in enumerate(files):
        im = Image.open(f).convert("RGBA")
        ox, oy = (i % 2) * col_w, 30 + (i // 2) * row_h
        x = ox + pad
        for bg in (alpha_check.DARK, alpha_check.LIGHT):
            for s in sizes:
                tile = Image.new("RGBA", (s, s), bg)
                tile.alpha_composite(im.resize((s, s), Image.LANCZOS))
                sheet.paste(tile.convert("RGB"), (x, oy + pad))
                x += s + pad
        d.text((ox + pad, oy + pad + max(sizes) + 1), os.path.basename(f)[:60], fill=(230, 230, 230))
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    sheet.save(out)


def cmd_pack(tree, batch, expected=None, quiet=False):
    say = (lambda *a: None) if quiet else print
    sprint = batch["sprint"]
    pending = batch["_dir"]
    ok = True
    failed = 0
    report = {"sprint": sprint, "sheets": {}, "flags": {}}
    files_by_id = {}
    report["images"] = {}
    say("== %s pack: %d ids in %d sheets + %d whole images"
        % (sprint, len(all_ids(batch)), len(batch["sheets"]), len(batch.get("images", []))))
    checks = [(int(s.get("cell", 256)), ident) for s in batch["sheets"] for ident in s["ids"]]
    checks += [(img["size"], img["id"]) for img in batch.get("images", [])]
    for cell, ident in checks:
        path = tree.export(ident)
        if not os.path.isfile(path):
            die("missing delivery PNG %s" % tree.rel(path))
        good, flagged, lines = check_export(path, cell)
        files_by_id[ident] = path
        if flagged:
            report["flags"][ident] = lines
        for line in lines:
            say("  %s: %s" % (ident, line))
        if not good:
            ok = False
            failed += 1
    say("EXPORTS %d/%d PASS (size, RGBA, transparent corners); alpha_check flags: %d"
        % (len(files_by_id) - failed, len(files_by_id), len(report["flags"])))
    if not ok:
        die("an export failed its hard checks (see above) — fix the export, never the pack")

    os.makedirs(tree.sheets, exist_ok=True)
    manifest = []
    for s in batch["sheets"]:
        name, cell = s["sheet"], int(s.get("cell", 256))
        out = os.path.join(tree.sheets, name + ".png")
        files = [files_by_id[i] for i in s["ids"]]
        if quiet:
            with open(os.devnull, "w") as null:
                old, sys.stdout = sys.stdout, null
                try:
                    rects = sprite_pack.pack(files, cell, out, name)
                finally:
                    sys.stdout = old
        else:
            rects = sprite_pack.pack(files, cell, out, name)
        # the rect sidecars wait in the batch folder until the upload is registered
        for ext in (".rects.json", ".rects.lua"):
            shutil.move(os.path.join(tree.sheets, name + ext), os.path.join(pending, name + ext))
        problems = rect_problems(rects, cell)
        say("RECT_CHECK %s %s (%d rects)" % (name, "PASS" if not problems else "FAIL: " + "; ".join(problems), len(rects)))
        bad = pixel_mismatches(out, rects, files_by_id)
        say("PIXEL_MATCH %s %d/%d (alpha-0 normalized)%s"
            % (name, len(rects) - len(bad), len(rects), "" if not bad else " MISMATCH " + ", ".join(bad)))
        tamper = tamper_control(out, rects, files_by_id)
        say("TAMPER %s %s" % (name, "PASS (two swapped cells reported FAIL)" if tamper else "FAIL (swap not caught)"))
        digest = sha256(out)
        tmp = tempfile.mkdtemp(prefix="import_batch_repack_")
        try:
            with open(os.devnull, "w") as null:
                old, sys.stdout = sys.stdout, null
                try:
                    sprite_pack.pack(files, cell, os.path.join(tmp, name + ".png"), name)
                finally:
                    sys.stdout = old
            again = sha256(os.path.join(tmp, name + ".png"))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        say("REPACK %s sha256 %s %s" % (name, digest, "identical" if again == digest else "DIFFERS " + again))
        if problems or bad or not tamper or again != digest:
            ok = False
        compare = None
        if expected:
            ref_png = os.path.join(expected, name + ".png")
            ref_json = os.path.join(expected, name + ".rects.json")
            if os.path.isfile(ref_png) and os.path.isfile(ref_json):
                ref_rects = load_json(ref_json)["rects"]
                ref = Image.open(ref_png).convert("RGBA")
                sheet = Image.open(out).convert("RGBA")
                same = differ = 0
                for ident, (x, y, w, h) in ref_rects.items():
                    if ident not in rects:
                        continue
                    mx, my, _, _ = rects[ident]
                    a = normalized(ref.crop((x, y, x + w, y + h)))
                    b = normalized(sheet.crop((mx, my, mx + w, my + h)))
                    if np.array_equal(a, b):
                        same += 1
                    else:
                        differ += 1
                moved = sum(1 for i in ref_rects if i in rects and list(rects[i]) != list(ref_rects[i]))
                compare = {"same": same, "differ": differ, "moved": moved, "refIds": len(ref_rects)}
                say("EXPECTED %s %d/%d reference cells pixel-identical, %d at a different slot, %d ids new"
                    % (name, same, same + differ, moved, len(rects) - same - differ))
                if differ:
                    ok = False
        report["sheets"][name] = {
            "png": tree.rel(out),
            "sha256": digest,
            "pixels": [SHEET_PX, SHEET_PX],
            "cell": cell,
            "icons": len(rects),
            "slots": (SHEET_PX // cell) ** 2,
            "displayName": s["displayName"],
            "expected": compare,
        }
        manifest.append({
            "file": tree.rel(out),
            "name": s["displayName"],
            "type": "decal",
            "description": "%s %s sprite sheet %s (%d icons, %d px cells)" % (GAME_NAME, sprint, name, len(rects), cell),
        })

    for img in batch.get("images", []):
        path = files_by_id[img["id"]]
        digest = sha256(path)
        report["images"][img["id"]] = {
            "png": tree.rel(path),
            "sha256": digest,
            "pixels": list(img["size"]),
            "displayName": img["displayName"],
        }
        manifest.append({
            "file": tree.rel(path),
            "name": img["displayName"],
            "type": "decal",
            "description": "%s %s image %s (%dx%d)" % (GAME_NAME, sprint, img["id"], img["size"][0], img["size"][1]),
        })
        say("IMAGE %s %dx%d sha256 %s (uploaded whole)" % (img["id"], img["size"][0], img["size"][1], digest))

    ids = all_ids(batch)
    contact = os.path.join(tree.sheets, sprint + "_contact.png")
    review = os.path.join(tree.sheets, sprint + "_review.html")
    files = [files_by_id[i] for i in ids]
    if quiet:
        with open(os.devnull, "w") as null:
            old, sys.stdout = sys.stdout, null
            try:
                contact_sheet.build_png(contact, files, tile=256, cols=8, bg="checker", title=sprint)
                contact_sheet.build_html(review, files, title="%s review - %d icons" % (sprint, len(ids)))
            finally:
                sys.stdout = old
    else:
        contact_sheet.build_png(contact, files, tile=256, cols=8, bg="checker",
                                title="%s - %d approved icons (%s)" % (sprint, len(ids), ", ".join(s["sheet"] for s in batch["sheets"])))
        contact_sheet.build_html(review, files, title="%s review - %d icons" % (sprint, len(ids)))
    montage = os.path.join(tree.root, "tmp", sprint.lower().replace("-", "_"), "readability.png")
    readability_montage(montage, files, "%s at 64 / 128 px on dark and light HUD tiles" % sprint)
    say("READABILITY montage %s (open it with vision; not committed)" % tree.rel(montage))

    write_json(os.path.join(pending, "upload_manifest.json"), manifest)
    report["contact"] = tree.rel(contact)
    report["review"] = tree.rel(review)
    report["ok"] = ok
    write_json(os.path.join(pending, "pack_report.json"), report)
    say("MANIFEST %s (%d uploads)" % (tree.rel(os.path.join(pending, "upload_manifest.json")), len(manifest)))
    say("PACK %s %s: %d sheets, %d icons" % (sprint, "PASS" if ok else "FAIL", len(manifest), len(ids)))
    return ok


# ------------------------------------------------------------------------------------ register

def ledger_rows(path):
    lines = ledger.load(path)
    out = {}
    for _, cells in ledger.rows(lines):
        out[cells[0]] = cells
    return out


def cmd_register(tree, batch, uploads_path, twins_path=None, dry=False, run_gen=True, quiet=False):
    say = (lambda *a: None) if quiet else print
    sprint = batch["sprint"]
    pending = batch["_dir"]
    report = load_json(os.path.join(pending, "pack_report.json"))
    if not report.get("ok"):
        die("pack_report.json says the pack did not PASS — re-run pack first")
    uploads = load_json(uploads_path)
    twins = load_json(twins_path) if twins_path else {}
    problems = []
    plan = []
    for s in batch["sheets"]:
        name, disp = s["sheet"], s["displayName"]
        up = uploads.get(disp)
        if not up:
            problems.append("no upload for %s (displayName %s) in %s" % (name, disp, uploads_path))
            continue
        decal = str(up.get("assetId") or up.get("decalAssetId") or "")
        image = str(up.get("imageAssetId") or twins.get(disp) or twins.get(name) or "")
        if not decal.isdigit():
            problems.append("%s: upload has no numeric assetId (the Decal)" % name)
        if not image.isdigit():
            problems.append("%s: no Image twin id (AssetTypeId 1) - add it to --twins as "
                            "{\"%s\": <imageAssetId>}; a Decal id does not render in ImageLabel" % (name, disp))
        if image and image == decal:
            problems.append("%s: imageAssetId equals the Decal id %s - that is not the Image twin" % (name, decal))
        if up.get("moderation") != "Approved":
            problems.append("%s: moderation is %r, not Approved (wait, then read it back)" % (name, up.get("moderation")))
        png = os.path.join(tree.sheets, name + ".png")
        want = report["sheets"].get(name, {}).get("sha256")
        if not os.path.isfile(png) or sha256(png) != want:
            problems.append("%s: sheets/%s.png is not the packed file (sha256 differs)" % (name, name))
        for ext in (".rects.json", ".rects.lua"):
            if not os.path.isfile(os.path.join(pending, name + ext)):
                problems.append("%s: pending %s%s missing (already registered?)" % (name, name, ext))
        plan.append((s, decal, image, up))
    iplan = []
    for img in batch.get("images", []):
        ident, disp = img["id"], img["displayName"]
        up = uploads.get(disp)
        if not up:
            problems.append("no upload for image %s (displayName %s) in %s" % (ident, disp, uploads_path))
            continue
        decal = str(up.get("assetId") or up.get("decalAssetId") or "")
        image = str(up.get("imageAssetId") or twins.get(disp) or twins.get(ident) or "")
        if not decal.isdigit():
            problems.append("%s: upload has no numeric assetId (the Decal)" % ident)
        if not image.isdigit() or image == decal:
            problems.append("%s: no Image twin id (AssetTypeId 1) - add {\"%s\": <imageAssetId>} to --twins"
                            % (ident, disp))
        if up.get("moderation") != "Approved":
            problems.append("%s: moderation is %r, not Approved" % (ident, up.get("moderation")))
        packed = report.get("images", {}).get(ident, {}).get("sha256")
        if not os.path.isfile(tree.export(ident)) or sha256(tree.export(ident)) != packed:
            problems.append("%s: %s is not the packed file (sha256 differs)" % (ident, tree.rel(tree.export(ident))))
        iplan.append((img, decal, image, up))
    ids_json = load_json(tree.upload_ids)
    for s in batch["sheets"]:
        if s["sheet"] in ids_json.get("sheets", {}) or s["sheet"] in ids_json.get("rects", {}):
            problems.append("upload_ids.json already has %s (add-only: never overwritten)" % s["sheet"])
    for img in batch.get("images", []):
        if img["id"] in ids_json.get("frames", {}):
            problems.append("upload_ids.json frames already has %s (add-only: never overwritten)" % img["id"])
    rows = ledger_rows(tree.ledger)
    deferred = set(batch.get("deferred", []))
    missing = [i for i in all_ids(batch) if i not in rows]
    if missing:
        problems.append("ledger has no row for %d id(s): %s - land the approval rows first "
                        "" % (len(missing), ", ".join(missing)))
    for ident in all_ids(batch):
        if ident in rows:
            status = rows[ident][3]
            want = "deferred-post-launch" if ident in deferred else "concept-approved"
            if status != want:
                problems.append("%s: ledger status %r, expected %r" % (ident, status, want))
    if run_gen:
        # gen_assetids formats with the repo's stylua; check it runs BEFORE anything is written
        try:
            p = subprocess.run(["stylua", "--version"], cwd=tree.root, capture_output=True, text=True)
            if p.returncode != 0:
                problems.append("stylua does not run here (%s) - export PATH=\"$HOME/.rokit/bin:$PATH\" "
                                "from the repo root" % (p.stderr.strip() or p.stdout.strip())[:120])
        except FileNotFoundError:
            problems.append("stylua is not on PATH - export PATH=\"$HOME/.rokit/bin:$PATH\" first")
    if problems:
        for p in problems:
            say("FAIL: " + p)
        die("REGISTER %s refused: %d problem(s), nothing written" % (sprint, len(problems)))

    for s, decal, image, up in plan:
        say("PLAN %s decal=%s image=%s icons=%d moderation=%s" % (s["sheet"], decal, image, len(s["ids"]), up.get("moderation")))
    for img, decal, image, up in iplan:
        say("PLAN image %s decal=%s image=%s %dx%d moderation=%s"
            % (img["id"], decal, image, img["size"][0], img["size"][1], up.get("moderation")))
    if dry:
        say("REGISTER %s dry-run PASS: %d sheets, %d ledger rows would move to uploaded (nothing written)"
            % (sprint, len(plan), len(all_ids(batch))))
        return True

    # 1) upload_ids.json, add-only, in the existing entry shape
    for s, decal, image, up in plan:
        name = s["sheet"]
        ids_json.setdefault("sheets", {})[name] = {
            "decalAssetId": int(decal),
            "imageAssetId": int(image),
            "image": "rbxassetid://%s" % image,
            "displayName": s["displayName"],
            "assetType": up.get("assetType") or "Decal",
            "moderation": up.get("moderation"),
            "state": up.get("state"),
            "sheet": "rbxassetid://%s" % decal,
            "pixels": [SHEET_PX, SHEET_PX],
            "cell": int(s.get("cell", 256)),
            "icons": len(s["ids"]),
        }
        ids_json.setdefault("rects", {})[name] = "assets/exports/ui192/sheets/%s.rects.json" % name
    for img, decal, image, up in iplan:
        ids_json.setdefault("frames", {})[img["id"]] = {
            "decalAssetId": int(decal),
            "imageAssetId": int(image),
            "image": "rbxassetid://%s" % image,
            "displayName": img["displayName"],
            "assetType": up.get("assetType") or "Decal",
            "moderation": up.get("moderation"),
            "state": up.get("state"),
            "decal": "rbxassetid://%s" % decal,
            "source": tree.rel(tree.export(img["id"])),
            "pixels": list(img["size"]),
            "sliceCenter": None,
        }
    write_json(tree.upload_ids, ids_json)
    say("UPLOAD_IDS +%d sheets +%d rects +%d plain images (%s)"
        % (len(plan), len(plan), len(iplan), tree.rel(tree.upload_ids)))
    # 2) the rect sidecars join the sheets
    for s, *_ in plan:
        for ext in (".rects.json", ".rects.lua"):
            shutil.move(os.path.join(pending, s["sheet"] + ext), os.path.join(tree.sheets, s["sheet"] + ext))
    say("RECTS moved into %s" % tree.rel(tree.sheets))
    # 3) ledger rows -> uploaded with the sheet's Image id
    lines = ledger.load(tree.ledger)
    note = batch.get("deferredNote") or "imported in %s's free sheet slots" % sprint
    flipped = 0
    flips = [(ident, image) for s, _, image, _ in plan for ident in s["ids"]]
    flips += [(img["id"], image) for img, _, image, _ in iplan]
    for ident, image in flips:
        force = ident in deferred
        buf = io.StringIO()
        old, sys.stdout = sys.stdout, buf
        try:
            ledger.cmd_set(tree.ledger, lines, ident, "uploaded", sprint, image,
                           note if force else None, force, False)
        finally:
            sys.stdout = old
        lines = ledger.load(tree.ledger)
        flipped += 1
    say("LEDGER %d rows -> uploaded (%d deferred rows moved with --force + note)" % (flipped, len(deferred)))
    if run_gen:
        for args in ([], ["--check"]):
            p = subprocess.run([sys.executable, os.path.join(HERE, "gen_assetids.py")] + args,
                               cwd=tree.root, capture_output=True, text=True)
            say((p.stdout + p.stderr).strip())
            if p.returncode != 0:
                die("gen_assetids.py %s failed AFTER upload_ids.json, the rect files and the ledger were "
                    "written - fix the cause, then run `python tools/assets/gen_assetids.py` and "
                    "`--check` by hand (do not re-run register: it is add-only)" % " ".join(args))
        p = subprocess.run([sys.executable, os.path.join(HERE, "ledger.py"), "check"],
                           cwd=tree.root, capture_output=True, text=True)
        say((p.stdout + p.stderr).strip().splitlines()[-1] if (p.stdout + p.stderr).strip() else "ledger check: no output")
    say("REGISTER %s PASS: %d sheets, %d ids. Next: lune run tests/lune/run.luau, then commit the files "
        "listed in the %s plan" % (sprint, len(plan), flipped, sprint))
    return True


# ------------------------------------------------------------------------------------ selftest

def selftest():
    tmp = tempfile.mkdtemp(prefix="import_batch_")
    checks = []

    def check(label, cond):
        checks.append((label, bool(cond)))

    try:
        tree = Tree(tmp)
        os.makedirs(tree.sheets)
        os.makedirs(os.path.dirname(tree.ledger))
        pending = os.path.join(tree.ui192, "pending", "T-IMP")
        os.makedirs(pending)
        colours = [(220, 60, 40), (40, 160, 70), (40, 90, 220), (240, 200, 30)]
        ids = ["ICO-TEST-A", "ICO-TEST-B", "ICO-TEST-C", "ICO-TEST-D"]
        for ident, c in zip(ids, colours):
            a = np.zeros((256, 256, 4), np.uint8)
            a[:, :, :3] = 77  # colour under alpha 0: must not break the pixel match
            a[40:216, 40:216] = c + (255,)
            Image.fromarray(a, "RGBA").save(tree.export(ident))
        wide = np.zeros((32, 64, 4), np.uint8)
        wide[6:26, 6:58] = (120, 80, 40, 255)
        Image.fromarray(wide, "RGBA").save(tree.export("UI-TEST-WIDE"))
        batch_path = os.path.join(pending, "batch.json")
        write_json(batch_path, {
            "sprint": "T-IMP", "userId": 1,
            "sheets": [{"sheet": "T-IMP_ICONS_1", "displayName": "GAME_T_ICONS_1", "cell": 256, "ids": ids}],
            "images": [{"id": "UI-TEST-WIDE", "displayName": "GAME_T_WIDE", "size": [64, 32]}],
            "deferred": ["ICO-TEST-D"], "deferredNote": "selftest",
        })
        rows = ["| %s | t | C | %s | %s |  | n |" % (i, "deferred-post-launch" if i == "ICO-TEST-D" else "concept-approved",
                                                  "" if i == "ICO-TEST-D" else "T-IMP") for i in ids]
        rows.append("| UI-TEST-WIDE | t | C | concept-approved | T-IMP |  | n |")
        with io.open(tree.ledger, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("# L\n\nRows: 5\n\n| ID | Category | Batch | Status | Sprint | Roblox Asset ID | Notes |\n|---|---|---|---|---|---|---|\n"
                     + "\n".join(rows) + "\n")
        write_json(tree.upload_ids, {"sheets": {}, "rects": {}, "frames": {}})
        batch = load_batch(batch_path)
        check("pack passes on clean art", cmd_pack(tree, batch, quiet=True))
        check("rect sidecars wait in the batch folder", os.path.isfile(os.path.join(pending, "T-IMP_ICONS_1.rects.json"))
              and not os.path.isfile(os.path.join(tree.sheets, "T-IMP_ICONS_1.rects.json")))
        man = load_json(os.path.join(pending, "upload_manifest.json"))
        check("manifest is the upload-batch shape", man and man[0]["type"] == "decal" and man[0]["name"] == "GAME_T_ICONS_1")
        up = os.path.join(tmp, "up.json")
        write_json(up, {"GAME_T_ICONS_1": {"assetId": "111", "moderation": "Approved", "state": "Active", "assetType": "Decal"},
                        "GAME_T_WIDE": {"assetId": "333", "moderation": "Approved", "state": "Active", "assetType": "Decal"}})
        try:
            cmd_register(tree, batch, up, None, quiet=True, run_gen=False)
            check("register refuses a sheet without an Image twin", False)
        except SystemExit:
            check("register refuses a sheet without an Image twin", True)
        tw = os.path.join(tmp, "tw.json")
        write_json(tw, {"GAME_T_ICONS_1": 222, "GAME_T_WIDE": 444})
        check("dry-run passes", cmd_register(tree, batch, up, tw, dry=True, quiet=True, run_gen=False))
        check("dry-run wrote nothing", load_json(tree.upload_ids)["sheets"] == {})
        check("register passes", cmd_register(tree, batch, up, tw, quiet=True, run_gen=False))
        ids_json = load_json(tree.upload_ids)
        check("upload_ids records the Image twin", ids_json["sheets"]["T-IMP_ICONS_1"]["imageAssetId"] == 222)
        r = ledger_rows(tree.ledger)
        check("ledger rows uploaded with the Image id", all(r[i][3] == "uploaded" and r[i][5] == "222" for i in ids))
        sheets, rects, *_ = gen_assetids.build(tmp, tree.ui192, tree.ledger)
        check("gen_assetids builds from the registered tree", sheets.get("T-IMP_ICONS_1") == "rbxassetid://222"
              and len(rects) == 4)
        check("a whole image lands in AssetIds.Images with its Image twin",
              gen_assetids.build(tmp, tree.ui192, tree.ledger)[3].get("UI-TEST-WIDE") == "rbxassetid://444")
        check("the whole image's ledger row is uploaded", ledger_rows(tree.ledger)["UI-TEST-WIDE"][5] == "444")
        try:
            cmd_register(tree, batch, up, tw, quiet=True, run_gen=False)
            check("a second register is refused (add-only)", False)
        except SystemExit:
            check("a second register is refused (add-only)", True)
        # negative control: a tampered export must fail the pixel match
        a = np.asarray(Image.open(tree.export("ICO-TEST-B"))).copy()
        a[128, 128] = (0, 0, 0, 255)
        Image.fromarray(a, "RGBA").save(tree.export("ICO-TEST-B"))
        rects_now = load_json(os.path.join(tree.sheets, "T-IMP_ICONS_1.rects.json"))["rects"]
        bad = pixel_mismatches(os.path.join(tree.sheets, "T-IMP_ICONS_1.png"), rects_now,
                               {i: tree.export(i) for i in ids})
        check("a changed export is caught by PIXEL_MATCH", bad == ["ICO-TEST-B"])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    ok = all(good for _, good in checks)
    for label, good in checks:
        print("%s: selftest %s" % ("PASS" if good else "FAIL", label))
    print("IMPORT_BATCH SELFTEST %s (%d checks)" % ("PASS" if ok else "FAIL", len(checks)))
    return ok


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("cmd", nargs="?", choices=["pack", "register"])
    ap.add_argument("batch", nargs="?")
    ap.add_argument("--expected", help="pack: folder with reference <sheet>.png + .rects.json to compare")
    ap.add_argument("--uploads", help="register: the roblox_cloud.py upload-batch --out json")
    ap.add_argument("--twins", help="register: {displayName|sheet: imageAssetId} for the Image twins")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return 0 if selftest() else 1
    if not (a.cmd and a.batch):
        ap.error("need pack|register <batch.json> (or --selftest)")
    tree = Tree(ROOT)
    batch = load_batch(a.batch)
    if a.cmd == "pack":
        return 0 if cmd_pack(tree, batch, a.expected) else 1
    if not a.uploads:
        ap.error("register needs --uploads <upload-batch --out json>")
    return 0 if cmd_register(tree, batch, a.uploads, a.twins, a.dry_run) else 1


if __name__ == "__main__":
    sys.exit(main())
