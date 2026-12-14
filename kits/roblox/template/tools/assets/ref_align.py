#!/usr/bin/env python
"""ref_align.py — turn an approved concept sheet (asset bible §2.6) into a reference pack.

This tool may write `<ID>_ref_v<n>.json` as `calibrated` from the MEASURED
silhouette and an approved target size that has a written source (bible §2.5). Sheets whose panels do not
agree stay UNSCALED CONCEPT and go on the redraw list. Python 3.10+, Pillow, numpy (no scipy). Deterministic:
same inputs, same bytes out; no AI, no network.

Usage
  python tools/assets/ref_align.py <ID> [--sheet PNG] [--targets docs/progress/ref_targets.json]
                                   [--out <ref dir>] [--check-only] [--evidence] [--selftest]
Exit codes: 0 = json written · 2 = a check failed, or no target/source (reasons printed, no json) · 1 = bad input.

Targets file (per ID):
  {"<ID>": {"sheet": "assets/source/<cat>/<ID>/ref/<ID>_ref_v1.png",
            "target": {"axis": "height"|"width", "studs": 4.0, "view": "front", "source": "<written source>"},
            "rects": {"front": [x,y,w,h], "side": [...], "back": [...]},   # only where auto-detect fails
            "facing": "left"|"right",                                       # side-panel nose direction override
            "asymmetry": [{"part": "...", "side": "+X"|"-X", "seen_in": ["front"], "note": "..."}]}}

Method
  1. Background: bilinear blend of the left/right border colours (handles plain and gradient pages); pixels within
     BG_TOL of it that touch the border (or form a page-sized region) are background. Foreground = the rest.
  2. Panels: foreground components after a DIL px dilation, small labels dropped by area; the three largest
     figures of the first row with >= 3 figures, in reading order = front / side / back (or the `rects`).
  3. Scale: pixels-per-stud = the target view's silhouette extent on the target axis / target.studs; the other
     views share it through the common height (checked, below).
  4. Checks (constants below): HEIGHT, WIDTH, GROUND, MIRROR, PANEL_MIRROR. Each prints PASS|FAIL <check> <numbers>.
  5. Outputs next to the sheet: <ID>_views_v<n>.png (aligned views, one scale, one ground line),
     <ID>_align_check.png (ground/height lines + front-vs-flipped-back difference map), <ID>_ref_v<n>.json.
House rule: the asset faces +Y, so in the FRONT panel the model's +X is on screen-left.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile

import numpy as np
from PIL import Image, ImageDraw

BG_TOL = 22          # max per-channel distance from the interpolated page colour for a background pixel
PAGE_FRAC = 0.015    # a background-coloured region this share of the image is page even if enclosed
DIL = 5              # px dilation that merges a figure's loose parts into one component
MIN_AREA_FRAC = 0.08  # a figure is >= this share of the largest component's area
MIN_H_FRAC = 0.30    # ... and >= this share of the tallest figure's height
HEIGHT_TOL = 0.04    # front/side/back silhouette heights within 4 %
WIDTH_TOL = 0.04     # front vs back width within 4 %
GROUND_TOL = 0.01    # ground rows within 1 % of the height
MIRROR_MIN = 0.80    # front vs flipped back IoU
PMIRROR_FLIP = 0.93  # PANEL_MIRROR: two panels are mirror images when IoU(a, flip b) >= this ...
PMIRROR_SAME = 0.80  # ... and IoU(a, b) < this
RECT_PAD = 4
VIEWS = ("front", "side", "back")


class BadInput(Exception):
    pass


# ------------------------------------------------------------------------------------------- image primitives

def label(mask):
    """4-connected labelling by run union-find (no scipy). Returns (labels int32, count)."""
    h, w = mask.shape
    parent = [0]

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    runs_all = []
    prev = []
    for y in range(h):
        row = np.concatenate(([0], mask[y].astype(np.int8), [0]))
        d = np.diff(row)
        starts, ends = np.flatnonzero(d == 1), np.flatnonzero(d == -1)
        cur = []
        j = 0
        for s, e in zip(starts, ends):
            lab = 0
            while j < len(prev) and prev[j][1] <= s:
                j += 1
            k = j
            while k < len(prev) and prev[k][0] < e:
                pl = prev[k][2]
                if lab == 0:
                    lab = find(pl)
                else:
                    ra, rb = find(lab), find(pl)
                    if ra != rb:
                        parent[max(ra, rb)] = min(ra, rb)
                    lab = min(ra, rb)
                k += 1
            if lab == 0:
                parent.append(len(parent))
                lab = len(parent) - 1
            cur.append((int(s), int(e), lab))
            runs_all.append((y, int(s), int(e), lab))
        prev = cur
    lut = np.zeros(len(parent), np.int32)
    roots = {}
    for i in range(1, len(parent)):
        r = find(i)
        lut[i] = roots.setdefault(r, len(roots) + 1)
    out = np.zeros((h, w), np.int32)
    for y, s, e, lab in runs_all:
        out[y, s:e] = lut[lab]
    return out, len(roots)


def dilate(mask, n):
    out = mask.copy()
    for _ in range(n):
        m = out.copy()
        m[1:, :] |= out[:-1, :]
        m[:-1, :] |= out[1:, :]
        m[:, 1:] |= out[:, :-1]
        m[:, :-1] |= out[:, 1:]
        out = m
    return out


def background_mask(rgb):
    """True where the pixel is page (plain or gradient border colour)."""
    h, w, _ = rgb.shape
    a = rgb.astype(np.float32)
    left = np.median(a[:, :4], axis=1)    # (h, 3)
    right = np.median(a[:, -4:], axis=1)
    t = np.linspace(0.0, 1.0, w, dtype=np.float32)[None, :, None]
    page = left[:, None, :] * (1 - t) + right[:, None, :] * t
    cand = np.abs(a - page).max(axis=2) <= BG_TOL
    lab, n = label(cand)
    if n == 0:
        return cand
    areas = np.bincount(lab.ravel(), minlength=n + 1)
    border = np.unique(np.concatenate((lab[0], lab[-1], lab[:, 0], lab[:, -1])))
    keep = np.zeros(n + 1, bool)
    keep[border] = True
    keep |= areas >= PAGE_FRAC * h * w
    keep[0] = False
    return keep[lab]


def tight(mask):
    ys, xs = np.nonzero(mask)
    if len(ys) == 0:
        return None
    return int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1  # x0, y0, x1, y1


def resize_mask(m, scale):
    if abs(scale - 1.0) < 1e-9:
        return m
    h, w = m.shape
    im = Image.fromarray((m * 255).astype(np.uint8), "L").resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.NEAREST)
    return np.asarray(im) > 127


def iou(a, b):
    u = np.logical_or(a, b).sum()
    return float(np.logical_and(a, b).sum() / u) if u else 0.0


def align_masks(a, b):
    """Place two tight masks on a common canvas: centred on x, bottoms on one row."""
    W = max(a.shape[1], b.shape[1])
    H = max(a.shape[0], b.shape[0])
    out = []
    for m in (a, b):
        c = np.zeros((H, W), bool)
        x0 = (W - m.shape[1]) // 2
        c[H - m.shape[0]:, x0:x0 + m.shape[1]] = m
        out.append(c)
    return out


# ------------------------------------------------------------------------------------------- panels

def find_panels(rgb, rects=None):
    """Return (panels dict view -> {rect, mask(tight), bbox(x0,y0,x1,y1), figures}, all_figures list) or raise BadInput."""
    bg = background_mask(rgb)
    fg = ~bg
    h, w = fg.shape
    if rects:
        panels = {}
        for v in VIEWS:
            if v not in rects:
                raise BadInput(f"targets rects missing '{v}'")
            x, y, rw, rh = [int(c) for c in rects[v]]
            sub = fg[y:y + rh, x:x + rw]
            tb = tight(sub)
            if tb is None:
                raise BadInput(f"rect {v} {rects[v]} has no foreground")
            panels[v] = {"mask": sub[tb[1]:tb[3], tb[0]:tb[2]], "bbox": (x + tb[0], y + tb[1], x + tb[2], y + tb[3])}
        return panels, list(panels.values())
    lab, n = label(dilate(fg, DIL))
    if n == 0:
        raise BadInput("no foreground found")
    area = np.bincount(lab[fg], minlength=n + 1)
    figs = []
    for L in range(1, n + 1):
        if area[L] == 0:
            continue
        m = (lab == L) & fg
        tb = tight(m)
        figs.append({"label": L, "area": int(area[L]), "bbox": tb, "mask": m[tb[1]:tb[3], tb[0]:tb[2]]})
    amax = max(f["area"] for f in figs)
    figs = [f for f in figs if f["area"] >= MIN_AREA_FRAC * amax]
    hmax = max(f["bbox"][3] - f["bbox"][1] for f in figs)
    figs = [f for f in figs if f["bbox"][3] - f["bbox"][1] >= MIN_H_FRAC * hmax]
    figs.sort(key=lambda f: f["bbox"][1])
    groups = []
    for f in figs:
        for g in groups:
            lo, hi = max(f["bbox"][1], g["lo"]), min(f["bbox"][3], g["hi"])
            if hi - lo >= 0.5 * min(f["bbox"][3] - f["bbox"][1], g["hi"] - g["lo"]):
                g["figs"].append(f)
                g["lo"], g["hi"] = min(g["lo"], f["bbox"][1]), max(g["hi"], f["bbox"][3])
                break
        else:
            groups.append({"lo": f["bbox"][1], "hi": f["bbox"][3], "figs": [f]})
    for g in groups:
        if len(g["figs"]) >= 3:
            top3 = sorted(sorted(g["figs"], key=lambda f: -f["area"])[:3], key=lambda f: f["bbox"][0])
            return dict(zip(VIEWS, top3)), figs
    raise BadInput("PANELS: found " + ", ".join(str(len(g["figs"])) for g in groups) + " figure(s) per row, need 3 in one row "
                   "(give `rects` in the targets file)")


def infer_facing(mask):
    """Heuristic nose direction: the upper 20 % of the silhouette leans toward the head/nose side. None when unclear."""
    h, w = mask.shape
    top = mask[: max(1, h // 5)]
    ys, xs = np.nonzero(top)
    if len(xs) == 0:
        return None
    off = (xs.mean() - (w - 1) / 2.0) / w
    if abs(off) < 0.02:
        return None
    return "right" if off > 0 else "left"


# ------------------------------------------------------------------------------------------- checks

def run_checks(panels, allfigs):
    """Return (results list of (name, ok, text), metrics)."""
    H = {v: panels[v]["mask"].shape[0] for v in VIEWS}
    Wd = {v: panels[v]["mask"].shape[1] for v in VIEWS}
    res = []
    hs = list(H.values())
    spread = (max(hs) - min(hs)) / max(hs)
    res.append(("HEIGHT", spread <= HEIGHT_TOL, f"front {H['front']} side {H['side']} back {H['back']} px, spread {spread * 100:.1f} % (max {HEIGHT_TOL * 100:g} %)"))
    wb = Wd["back"] * H["front"] / H["back"]
    wdiff = abs(Wd["front"] - wb) / max(Wd["front"], wb)
    res.append(("WIDTH", wdiff <= WIDTH_TOL, f"front {Wd['front']} px vs back {wb:.0f} px (at front height), diff {wdiff * 100:.1f} % (max {WIDTH_TOL * 100:g} %)"))
    grounds = [panels[v]["bbox"][3] for v in VIEWS]
    gdiff = (max(grounds) - min(grounds)) / (sum(hs) / 3.0)
    res.append(("GROUND", gdiff <= GROUND_TOL, f"ground rows front {grounds[0]} side {grounds[1]} back {grounds[2]}, spread {gdiff * 100:.2f} % of height (max {GROUND_TOL * 100:g} %)"))
    f = panels["front"]["mask"]
    b = resize_mask(panels["back"]["mask"][:, ::-1], H["front"] / H["back"])
    fa, ba = align_masks(f, b)
    mi = iou(fa, ba)
    diff = np.logical_and(fa, ~ba)
    lab, n = label(dilate(diff, 2))
    notes = []
    if n:
        areas = np.bincount(lab[diff], minlength=n + 1)
        for L in range(1, n + 1):
            if areas[L] >= 0.003 * fa.sum():
                xs = np.nonzero((lab == L) & diff)[1]
                side = "+X (screen-left)" if xs.mean() < fa.shape[1] / 2 else "-X (screen-right)"
                notes.append(f"front-only region {int(areas[L])} px at model {side}")
    res.append(("MIRROR", mi >= MIRROR_MIN, f"front vs flipped back IoU {mi:.3f} (min {MIRROR_MIN})" + ("; " + "; ".join(notes[:4]) if notes else "")))
    amb = []
    for i, a in enumerate(allfigs):
        for c in allfigs[i + 1:]:
            if (a is panels["front"] and c is panels["back"]) or (a is panels["back"] and c is panels["front"]):
                continue
            ma, mc = a["mask"], c["mask"]
            if abs(ma.shape[0] - mc.shape[0]) > 0.06 * max(ma.shape[0], mc.shape[0]):
                continue
            x, y = align_masks(ma, mc[:, ::-1])
            x2, y2 = align_masks(ma, mc)
            if iou(x, y) >= PMIRROR_FLIP and iou(x2, y2) < PMIRROR_SAME:
                amb.append(f"panels at x={a['bbox'][0]} and x={c['bbox'][0]} are mirror images (IoU flipped {iou(x, y):.2f}, same {iou(x2, y2):.2f})")
    res.append(("PANEL_MIRROR", not amb, "AMBIGUOUS_SIDE: " + "; ".join(amb) if amb else "no mirrored panel pair"))
    return res, {"heights": H, "widths": Wd, "mirror_iou": mi}


# ------------------------------------------------------------------------------------------- outputs

def render_outputs(rgb, panels, ppx_scale_to, out_views, out_check, results, metrics):
    """Aligned canvas: every panel resampled to the front height (one scale), bottoms on one ground line."""
    Hf = panels["front"]["mask"].shape[0]
    tiles = []
    for v in VIEWS:
        x0, y0, x1, y1 = panels[v]["bbox"]
        k = Hf / panels[v]["mask"].shape[0]
        crop = Image.fromarray(rgb[y0:y1, x0:x1])
        a = Image.fromarray((panels[v]["mask"] * 255).astype(np.uint8), "L")
        nw, nh = max(1, round(crop.width * k)), max(1, round(crop.height * k))
        tiles.append((v, crop.resize((nw, nh), Image.LANCZOS), a.resize((nw, nh), Image.NEAREST)))
    gap, pad = 24, 24
    W = sum(t[1].width for t in tiles) + gap * (len(tiles) - 1) + 2 * pad
    Hc = Hf + 2 * pad + 8
    ground = pad + Hf
    canvas = Image.new("RGBA", (W, Hc), (0, 0, 0, 0))
    layout = {}
    x = pad
    for v, im, a in tiles:
        canvas.paste(im.convert("RGBA"), (x, ground - im.height), a)
        layout[v] = {"rect": [x, ground - im.height, im.width, im.height]}
        x += im.width + gap
    canvas.save(out_views)
    chk = Image.new("RGB", canvas.size, (235, 235, 235))
    chk.paste(canvas, (0, 0), canvas)
    d = ImageDraw.Draw(chk)
    d.line([(0, ground), (W, ground)], fill=(220, 0, 0), width=1)
    d.line([(0, pad), (W, pad)], fill=(0, 0, 220), width=1)
    f = panels["front"]["mask"]
    b = resize_mask(panels["back"]["mask"][:, ::-1], Hf / panels["back"]["mask"].shape[0])
    fa, ba = align_masks(f, b)
    dm = np.full(fa.shape + (3,), 235, np.uint8)
    dm[np.logical_and(fa, ba)] = (128, 128, 128)
    dm[np.logical_and(fa, ~ba)] = (220, 40, 40)
    dm[np.logical_and(~fa, ba)] = (40, 40, 220)
    dim = Image.fromarray(dm)
    full = Image.new("RGB", (W + dim.width + gap, Hc + 16 * (len(results) + 1)), (255, 255, 255))
    full.paste(chk, (0, 0))
    full.paste(dim, (W + gap, ground - dim.height))
    d = ImageDraw.Draw(full)
    for i, (name, ok, text) in enumerate(results):
        d.text((6, Hc + 16 * i), f"{'PASS' if ok else 'FAIL'} {name} {text}"[:230], fill=(0, 0, 0) if ok else (200, 0, 0))
    full.save(out_check)
    return {"file": os.path.basename(out_views), "ground_y": ground, "views": layout}


def version_of(sheet):
    m = re.search(r"_v(\d+)\.png$", os.path.basename(sheet))
    return int(m.group(1)) if m else 1


# ------------------------------------------------------------------------------------------- main flow

def align(asset_id, sheet, entry, out_dir=None, check_only=False, quiet=False, evidence=False):
    """Return (exit code, results, json dict or None)."""
    def say(s):
        if not quiet:
            print(s, flush=True)
    if not os.path.exists(sheet):
        raise BadInput(f"sheet not found: {sheet}")
    rgb = np.asarray(Image.open(sheet).convert("RGB"))
    panels, figs = find_panels(rgb, (entry or {}).get("rects"))
    results, metrics = run_checks(panels, figs)
    for name, ok, text in results:
        say(f"{'PASS' if ok else 'FAIL'} {name} {text}")
    ok_all = all(r[1] for r in results)
    tgt = (entry or {}).get("target") or {}
    reasons = [f"{n}: {t}" for n, ok, t in results if not ok]
    if not (isinstance(tgt.get("studs"), (int, float)) and tgt["studs"] > 0 and str(tgt.get("source", "")).strip()):
        reasons.append("NO_TARGET: no target size with a written source (UNSCALED CONCEPT)")
        ok_all = False
    has_target = not any(r.startswith("NO_TARGET") for r in reasons)
    if not ok_all and not (evidence and has_target):
        say("REF_ALIGN FAIL " + asset_id + " — " + " | ".join(reasons))
        return 2, results, None
    axis = tgt.get("axis", "height")
    view = tgt.get("view", "front")
    if axis not in ("height", "width") or view not in VIEWS:
        raise BadInput("target axis must be height|width and view front|side|back")
    ext = panels[view]["mask"].shape[0 if axis == "height" else 1]
    ppx = ext / float(tgt["studs"])
    facing = (entry or {}).get("facing") or infer_facing(panels["side"]["mask"]) or "left"
    h, w, _ = rgb.shape
    n = version_of(sheet)
    views = {}
    for v in VIEWS:
        x0, y0, x1, y1 = panels[v]["bbox"]
        rx0, ry0, rx1, ry1 = max(0, x0 - RECT_PAD), max(0, y0 - RECT_PAD), min(w, x1 + RECT_PAD), min(h, y1 + RECT_PAD)
        views[v] = {"rect": [rx0, ry0, rx1 - rx0, ry1 - ry0], "baseline_y": y1, "silhouette_px": y1 - y0, "silhouette_w_px": x1 - x0}
    views["side"]["facing"] = facing
    failed = [] if ok_all else reasons
    meta = {"id": asset_id, "sheet": os.path.basename(sheet), "image_size": [w, h], "views": views,
            "scale": {"status": "calibrated" if ok_all else "advisory", "pixels_per_stud": round(ppx, 4),
                      "target": {"axis": axis, "studs": float(tgt["studs"]), "view": view, "source": tgt["source"]}},
            "asymmetry": list((entry or {}).get("asymmetry") or []),
            "pack": {"tool": "ref_align.py", "views_png": f"{asset_id}_views_v{n}.png", "check_png": f"{asset_id}_align_check.png",
                     "checks": {name: bool(ok) for name, ok, _ in results}, "mirror_iou": round(metrics["mirror_iou"], 4), "failed": failed},
            "_what": "Written by tools/assets/ref_align.py. The asset faces +Y: in the FRONT panel the model's +X is on screen-left."}
    if check_only:
        say(f"REF_ALIGN PASS {asset_id} (check-only) {ppx:.2f} px/stud")
        return 0, results, meta
    out_dir = out_dir or os.path.dirname(os.path.abspath(sheet))
    os.makedirs(out_dir, exist_ok=True)
    canvas = render_outputs(rgb, panels, ppx, os.path.join(out_dir, meta["pack"]["views_png"]), os.path.join(out_dir, meta["pack"]["check_png"]), results, metrics)
    canvas["ppx"] = round(ppx * panels["front"]["mask"].shape[0] / panels[view]["mask"].shape[0], 4)
    meta["pack"]["canvas"] = canvas
    jp = os.path.join(out_dir, f"{asset_id}_ref_v{n}.json")
    with open(jp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(meta, fh, indent=1, sort_keys=True)
        fh.write("\n")
    if not ok_all:
        say(f"REF_ALIGN EVIDENCE-ONLY {asset_id} {ppx:.2f} px/stud -> {jp} (checks failed: advisory, ref_setup.py refuses it)")
        return 2, results, meta
    say(f"REF_ALIGN PASS {asset_id} {ppx:.2f} px/stud -> {jp}")
    return 0, results, meta


# ------------------------------------------------------------------------------------------- selftest

def _figure(d, x, ground, w, h, arm="left", box=True):
    """Body box + head + one arm blob on `arm` side (asymmetric so mirror errors show)."""
    d.rectangle([x, ground - h, x + w, ground], fill=(150, 90, 40))
    d.rectangle([x + w * 0.3, ground - h - 0, x + w * 0.7, ground - h + h * 0.15], fill=(90, 50, 20))
    if arm == "left":
        d.rectangle([x - w * 0.35, ground - h * 0.7, x, ground - h * 0.4], fill=(150, 90, 40))
    else:
        d.rectangle([x + w, ground - h * 0.7, x + w * 1.35, ground - h * 0.4], fill=(150, 90, 40))


def _sheet(path, gradient=False, back_scale=1.0, side_ground=0, extra_mirror=False, size=(1200, 800)):
    W, H = size
    im = Image.new("RGB", size, (250, 250, 250))
    if gradient:
        a = np.zeros((H, W, 3), np.uint8)
        a[:] = np.linspace(215, 250, W, dtype=np.uint8)[None, :, None]
        im = Image.fromarray(a)
    d = ImageDraw.Draw(im)
    g = 440
    _figure(d, 160, g, 160, 360, "left")
    _figure(d, 520, g + side_ground, 200, 360, "right")
    _figure(d, 900, g, 160 * back_scale, 360, "right")
    d.text((40, 20), "FRONT   SIDE   BACK", fill=(0, 0, 0))
    if extra_mirror:
        _figure(d, 160, 900, 160, 360, "right")
    im.save(path)


def selftest():
    tmp = tempfile.mkdtemp(prefix="ref_align_")
    here = os.path.dirname(os.path.abspath(__file__))
    setup = os.path.join(here, "..", "blender", "ref_setup.py")
    tgt = {"target": {"axis": "height", "studs": 6.0, "view": "front", "source": "selftest: synthetic 6-stud target"}, "facing": "right"}
    ok = True

    def check(cond, label_):
        nonlocal ok
        print(f"{'PASS' if cond else 'FAIL'}: {label_}", flush=True)
        ok &= bool(cond)

    def run(name, entry, **kw):
        sp = os.path.join(tmp, f"{name}_ref_v1.png")
        _sheet(sp, **kw)
        code, res, meta = align(name, sp, entry, out_dir=os.path.join(tmp, "out"), quiet=True)
        return code, {r[0]: r[1] for r in res}, meta, sp

    code, res, meta, sp = run("T-OK", tgt)
    check(code == 0 and all(res.values()), f"agreeing sheet passes every check and writes a json {res}")
    jp = os.path.join(tmp, "out", "T-OK_ref_v1.json")
    check(os.path.exists(jp) and os.path.exists(os.path.join(tmp, "out", "T-OK_views_v1.png")) and os.path.exists(os.path.join(tmp, "out", "T-OK_align_check.png")), "json + views + align_check written")
    shutil_sheet = os.path.join(tmp, "out", "T-OK_ref_v1.png")
    Image.open(sp).save(shutil_sheet)
    r = subprocess.run([sys.executable, setup, "--", "--json", jp, "--dry-run"], capture_output=True, text=True)
    check(r.returncode == 0, f"ref_setup.py --dry-run exits 0 on the written json (got {r.returncode}) {r.stdout.strip()[-120:]}")
    check(abs(meta["scale"]["pixels_per_stud"] - 360 / 6.0) < 1.5, f"pixels_per_stud ~ 60 ({meta['scale']['pixels_per_stud']})")
    with open(jp, "rb") as fh:
        bytes1 = fh.read()
    code2, _, meta2, _ = run("T-OK", tgt)
    with open(jp, "rb") as fh:
        bytes2 = fh.read()
    check(json.dumps(meta, sort_keys=True) == json.dumps(meta2, sort_keys=True) and bytes1 == bytes2, "deterministic: same inputs, same json bytes")
    code, res, _, _ = run("T-GRAD", tgt, gradient=True)
    check(code == 0 and all(res.values()), "gradient background passes")
    code, res, _, _ = run("T-WIDE", tgt, back_scale=1.10)
    check(code == 2 and res.get("WIDTH") is False, f"NEGATIVE: back panel 10 % wider -> WIDTH FAIL, exit 2 ({res})")
    code, res, _, _ = run("T-FLOAT", tgt, side_ground=-40)
    check(code == 2 and res.get("GROUND") is False, f"NEGATIVE: floating side panel -> GROUND FAIL, exit 2 ({res})")
    code, res, _, _ = run("T-MIRROR", tgt, extra_mirror=True, size=(1200, 1000))
    check(code == 2 and res.get("PANEL_MIRROR") is False, f"NEGATIVE: two mirrored panels -> AMBIGUOUS_SIDE, exit 2 ({res})")
    code, res, meta, _ = run("T-NOSRC", {"target": {"axis": "height", "studs": 6.0, "view": "front", "source": ""}})
    check(code == 2 and meta is None and all(res.values()), "NEGATIVE: no written source -> exit 2, no json")
    lab, n = label(np.array([[1, 1, 0, 1], [0, 1, 0, 1], [1, 0, 0, 1]], bool))
    check(n == 3, f"label() finds 3 components ({n})")
    print(f"REF_ALIGN SELFTEST {'PASS' if ok else 'FAIL'} ({tmp})", flush=True)
    return ok


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("id", nargs="?")
    ap.add_argument("--sheet")
    ap.add_argument("--targets", default="docs/progress/ref_targets.json")
    ap.add_argument("--out")
    ap.add_argument("--check-only", action="store_true")
    ap.add_argument("--evidence", action="store_true", help="write an advisory pack even when checks fail (exit 2; for side_check/ref_iou calibration only)")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return 0 if selftest() else 1
    if not a.id:
        ap.error("need an <ID> or --selftest")
    try:
        entry = {}
        if os.path.exists(a.targets):
            with open(a.targets, encoding="utf-8-sig") as fh:
                entry = json.load(fh).get(a.id) or {}
        sheet = a.sheet or entry.get("sheet")
        if not sheet:
            raise BadInput(f"no sheet: pass --sheet or add '{a.id}' to {a.targets}")
        code, _, _ = align(a.id, sheet, entry, a.out, a.check_only, evidence=a.evidence)
        return code
    except BadInput as e:
        print(f"REF_ALIGN ERROR: {e}", flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
