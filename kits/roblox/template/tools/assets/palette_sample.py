#!/usr/bin/env python
"""palette_sample.py — sample the dominant colours of approved concept regions (asset bible §2.6) for palette swatches.


Usage
  python tools/assets/palette_sample.py --regions tools/blender/palettes/CONFIRMATION_regions.json
         [--sheet docs/evidence/<task>/palette_confirmation.png] [--md -] [--k 4]
  python tools/assets/palette_sample.py --selftest

Regions JSON: {"images_root": "assets/source", "regions": [
    {"swatch": "leaf_green_proposed", "image": "environment/ENV-FOREST/ref/ENV-FOREST_ref_v1.png",
     "box": [x0, y0, x1, y1], "pick": "largest" | "darkest" | "lightest" | "second", "note": "..."}, ...]}
For every region the box is cropped, k-means (k clusters, deterministic seed) runs on its pixels,
the cluster chosen by `pick` is the SAMPLED hex, and all clusters are printed with their share so a
reviewer can see why. --sheet writes one PNG row per region: crop | sampled | proposed | all clusters.
Nothing here edits the palette JSON: the decision stays with a person (CONFIRMATION.md), and the
final hex values are written into base.json by hand.
"""
import argparse
import json
import os
import sys

import numpy as np
from PIL import Image, ImageDraw, ImageFont

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))


def _font(size=14):
    for name in ("arial.ttf", "segoeui.ttf", "DejaVuSans.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            pass
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def hex_of(rgb):
    return "#%02X%02X%02X" % tuple(int(round(float(c))) for c in rgb)


def rgb_of(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def kmeans(px, k=4, iters=25, seed=7):
    """px: (n, 3) float array. Deterministic k-means++ init. Returns centres sorted by share desc."""
    rng = np.random.default_rng(seed)
    n = len(px)
    k = max(1, min(k, n))
    centres = [px[rng.integers(n)]]
    for _ in range(1, k):
        d = np.min([np.sum((px - c) ** 2, axis=1) for c in centres], axis=0)
        p = d / d.sum() if d.sum() > 0 else np.full(n, 1.0 / n)
        centres.append(px[rng.choice(n, p=p)])
    centres = np.array(centres, dtype=float)
    labels = np.zeros(n, dtype=int)
    for _ in range(iters):
        dist = np.stack([np.sum((px - c) ** 2, axis=1) for c in centres], axis=1)
        new = dist.argmin(axis=1)
        if np.array_equal(new, labels) and _ > 0:
            break
        labels = new
        for i in range(k):
            m = labels == i
            if m.any():
                centres[i] = px[m].mean(axis=0)
    shares = np.bincount(labels, minlength=k) / n
    order = np.argsort(-shares)
    return [(centres[i], float(shares[i])) for i in order]


def _lab(rgb255):
    def lin(c):
        c = c / 255.0
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (lin(c) for c in rgb255)
    x = (0.4124 * r + 0.3576 * g + 0.1805 * b) / 0.95047
    y = (0.2126 * r + 0.7152 * g + 0.0722 * b)
    z = (0.0193 * r + 0.1192 * g + 0.9505 * b) / 1.08883

    def f(t):
        return t ** (1 / 3) if t > 0.008856 else 7.787 * t + 16 / 116
    fx, fy, fz = f(x), f(y), f(z)
    return (116 * fy - 16, 500 * (fx - fy), 200 * (fy - fz))


def de76(hex_a, hex_b):
    """CIELAB dE76 between two hex colours (same formula as palette_remap.py)."""
    a, b = _lab(rgb_of(hex_a)), _lab(rgb_of(hex_b))
    return float(sum((i - j) ** 2 for i, j in zip(a, b)) ** 0.5)


def luma(rgb):
    return 0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]


def pick_cluster(clusters, pick):
    if pick == "largest":
        return clusters[0]
    if pick == "second":
        return clusters[1] if len(clusters) > 1 else clusters[0]
    if pick == "darkest":
        return min(clusters, key=lambda c: luma(c[0]))
    if pick == "lightest":
        return max(clusters, key=lambda c: luma(c[0]))
    if isinstance(pick, int):
        return clusters[min(pick, len(clusters) - 1)]
    raise SystemExit(f"unknown pick: {pick}")


def sample_region(img, box, k, pick):
    crop = img.crop(tuple(box)).convert("RGB")
    px = np.asarray(crop, dtype=float).reshape(-1, 3)
    clusters = kmeans(px, k=k)
    centre, share = pick_cluster(clusters, pick)
    return crop, clusters, centre, share


def run(regions_path, sheet=None, md=None, k=4, palette=None):
    spec = json.load(open(regions_path, encoding="utf-8"))
    root = os.path.join(ROOT, spec.get("images_root", "assets/source"))
    proposed = {}
    if palette and os.path.exists(palette):
        proposed = {s["name"]: s["hex"] for s in json.load(open(palette, encoding="utf-8"))["swatches"]}
    rows, cache = [], {}
    for r in spec["regions"]:
        path = os.path.join(root, r["image"])
        if path not in cache:
            cache[path] = Image.open(path)
        img = cache[path]
        crop, clusters, centre, share = sample_region(img, r["box"], r.get("k", k), r.get("pick", "largest"))
        rows.append({"swatch": r["swatch"], "image": r["image"], "box": r["box"], "pick": r.get("pick", "largest"),
                     "sampled": hex_of(centre), "share": round(share, 2),
                     "clusters": [(hex_of(c), round(s, 2)) for c, s in clusters],
                     "proposed": r.get("proposed") or proposed.get(r["swatch"]), "note": r.get("note", ""), "_crop": crop})
        rows[-1]["dE"] = round(de76(rows[-1]["proposed"], rows[-1]["sampled"]), 1) if rows[-1]["proposed"] else None
    for row in rows:
        cl = " ".join(f"{h}({s:.0%})" for h, s in row["clusters"])
        print(f"SAMPLE {row['swatch']:28} {row['sampled']} share={row['share']:.0%} pick={row['pick']:8} "
              f"proposed={row['proposed']} dE={row['dE']} from {row['image']} box={row['box']} clusters: {cl}", flush=True)
    if sheet:
        write_sheet(rows, sheet)
    if md:
        text = md_table(rows)
        if md == "-":
            print(text)
        else:
            os.makedirs(os.path.dirname(os.path.abspath(md)) or ".", exist_ok=True)
            open(md, "w", encoding="utf-8", newline="\n").write(text)
    return rows


def md_table(rows):
    out = ["| Swatch | Proposed | Sampled (share) | dE76 | Pick | Image (box) | Other clusters |", "|---|---|---|---|---|---|---|"]
    for r in rows:
        others = ", ".join(f"{h} {s:.0%}" for h, s in r["clusters"] if h != r["sampled"])
        out.append(f"| {r['swatch']} | {r['proposed'] or '-'} | {r['sampled']} ({r['share']:.0%}) | {r['dE'] if r['dE'] is not None else '-'} | {r['pick']} | "
                   f"{os.path.basename(r['image'])} {r['box']} | {others} |")
    return "\n".join(out) + "\n"


def write_sheet(rows, out_png, tile=160):
    f, fs = _font(13), _font(11)
    w = tile * 2 + 4 * 90 + 40
    h = len(rows) * (tile + 30) + 40
    sheet = Image.new("RGB", (w, h), (40, 40, 44))
    d = ImageDraw.Draw(sheet)
    d.text((10, 8), "crop | sampled | proposed | clusters (share)  —  palette confirmation (vision check: does SAMPLED read as the concept's material?)", fill=(230, 230, 230), font=f)
    y = 36
    for r in rows:
        crop = r["_crop"].copy()
        crop.thumbnail((tile, tile))
        sheet.paste(crop, (10, y))
        x = 20 + tile
        d.rectangle([x, y, x + 90, y + tile], fill=rgb_of(r["sampled"]))
        d.text((x + 4, y + tile - 16), r["sampled"], fill=(0, 0, 0), font=fs)
        x += 100
        if r["proposed"]:
            d.rectangle([x, y, x + 90, y + tile], fill=rgb_of(r["proposed"]))
            d.text((x + 4, y + tile - 16), r["proposed"], fill=(0, 0, 0), font=fs)
        x += 100
        ch = tile // max(1, len(r["clusters"]))
        for i, (hx, s) in enumerate(r["clusters"]):
            d.rectangle([x, y + i * ch, x + 90, y + (i + 1) * ch - 1], fill=rgb_of(hx))
            d.text((x + 4, y + i * ch + 2), f"{hx} {s:.0%}", fill=(0, 0, 0), font=fs)
        x += 100
        d.text((x, y), r["swatch"], fill=(255, 255, 255), font=f)
        d.text((x, y + 18), os.path.basename(r["image"]), fill=(200, 200, 200), font=fs)
        d.text((x, y + 34), f"pick={r['pick']} box={r['box']}", fill=(200, 200, 200), font=fs)
        if r["note"]:
            d.text((x, y + 50), r["note"][:60], fill=(200, 200, 200), font=fs)
        y += tile + 30
    os.makedirs(os.path.dirname(os.path.abspath(out_png)) or ".", exist_ok=True)
    sheet.save(out_png)
    print(f"PALETTE_SAMPLE sheet {out_png} ({len(rows)} rows)", flush=True)


def selftest():
    import tempfile
    tmp = tempfile.mkdtemp(prefix="palsample_")
    img = Image.new("RGB", (200, 100), (200, 50, 50))          # left: red
    ImageDraw.Draw(img).rectangle([100, 0, 200, 100], fill=(40, 120, 220))   # right: blue
    ImageDraw.Draw(img).rectangle([120, 20, 140, 40], fill=(10, 10, 10))     # small dark speck in the blue
    os.makedirs(os.path.join(tmp, "src"), exist_ok=True)
    img.save(os.path.join(tmp, "src", "concept.png"))
    spec = {"images_root": os.path.relpath(os.path.join(tmp, "src"), ROOT), "regions": [
        {"swatch": "blue_proposed", "image": "concept.png", "box": [100, 0, 200, 100], "pick": "largest", "proposed": "#2878DC"},
        {"swatch": "speck", "image": "concept.png", "box": [100, 0, 200, 100], "pick": "darkest"},
        {"swatch": "red_wrong_box", "image": "concept.png", "box": [0, 0, 100, 100], "pick": "largest", "proposed": "#2878DC"}]}
    rp = os.path.join(tmp, "regions.json")
    json.dump(spec, open(rp, "w"))
    sheet = os.path.join(tmp, "sheet.png")
    rows = run(rp, sheet=sheet, md=os.path.join(tmp, "t.md"), k=3)
    ok = True

    def say(c, label, detail=""):
        print(f"{'PASS' if c else 'FAIL'}: {label}" + (f" — {detail}" if detail else ""))
        return bool(c)
    ok &= say(rows[0]["sampled"] == "#2878DC", "selftest largest cluster of the blue box is the blue", rows[0]["sampled"])
    ok &= say(rows[1]["sampled"] == "#0A0A0A", "selftest darkest pick finds the speck", rows[1]["sampled"])
    ok &= say(rows[2]["sampled"] == "#C83232" and rows[2]["sampled"] != rows[2]["proposed"],
              "selftest negative control: a box over the red does NOT confirm the blue proposal", rows[2]["sampled"])
    ok &= say(os.path.exists(sheet) and os.path.exists(os.path.join(tmp, "t.md")), "selftest sheet + md written")
    ok &= say(kmeans(np.array([[0.0, 0, 0]] * 5), k=4)[0][1] == 1.0, "selftest k-means survives k > distinct colours")
    ok &= say(de76("#FFFFFF", "#FFFFFF") == 0.0 and 95 < de76("#000000", "#FFFFFF") < 105 and rows[2]["dE"] > 25,
              "selftest dE76: identical = 0, black-white ~100, wrong box far from proposal", f"{rows[2]['dE']}")
    print(f"PALETTE_SAMPLE SELFTEST {'PASS' if ok else 'FAIL'} ({tmp})")
    return ok


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--regions")
    ap.add_argument("--sheet")
    ap.add_argument("--md", help="markdown table path, or - for stdout")
    ap.add_argument("--k", type=int, default=4)
    ap.add_argument("--palette", default=os.path.join(ROOT, "tools", "blender", "palettes", "base.json"))
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return 0 if selftest() else 1
    if not a.regions:
        ap.error("--regions <json> or --selftest")
    run(a.regions, sheet=a.sheet, md=a.md, k=a.k, palette=a.palette)
    return 0


if __name__ == "__main__":
    sys.exit(main())
