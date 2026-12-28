#!/usr/bin/env python
"""whitebg_cut.py — cut a flat white background to alpha and export an icon at its import size.

For white-background masters (e.g. ChatGPT finals, request rule "plain flat white background")
when no background-removal tool is at hand. The method: an edge flood fill from the border over near-white pixels that stops at the thick dark
outline. Python 3.10+, Pillow, numpy. Deterministic; no network.

Media_Gen: images made with the Media_Gen MCP server (library "game") can come back
already cut: generate_image with transparent_background, or remove_background (BiRefNet) on a
finished job. Those RGBA PNGs skip this tool; it stays for ChatGPT's white-background masters.

Usage
  python tools/assets/whitebg_cut.py <master.png> --out <ID>_v1.png --size 256 [--size2 256x128]
                                     [--keep-holes] [--margin 0.06]
  python tools/assets/whitebg_cut.py --batch <spec.json>        # [{"src","out","size","keepHoles"?}]
  python tools/assets/whitebg_cut.py --selftest

Steps
  1. bg colour = median of the border pixels (must be near-white, else the file is refused).
  2. BACKGROUND = the near-white pixels (every channel within --tol of bg, low saturation)
     connected to the border (PIL flood fill, so it can never cross the dark outline).
  3. HOLES: an enclosed near-white region of >= --hole-area px whose pixels are >= 95 % within 4
     of bg colour is background seen through the art (a life ring, a chair frame) and is cut
     too — unless --keep-holes (white art such as paper or a goose is never that flat; the
     contact sheet on dark AND light tiles is the check).
  4. EDGE: the pixels within 2 px of the background are anti-aliasing between the white and the
     outline: for the low-saturation ones alpha is un-blended from white along the grey axis
     (a = (bgLum - lum) / (bgLum - outlineLum)) and the colour is recovered as
     (c - (1 - a) * bg) / a, so no white halo survives; saturated edge pixels stay opaque.
  5. EXPORT: crop to the alpha bbox, fit inside (size - 2 * margin) keeping aspect, centre on a
     transparent canvas of the target size (square N or WxH), premultiplied LANCZOS resize.
Prints CUT <out> PASS ... with the cut share, holes cut and export size.
"""
import argparse
import io
import json
import os
import sys

import numpy as np
from PIL import Image, ImageDraw

TOL = 18  # how far from the bg colour a pixel may be and still be background (per channel)
SAT = 14  # max channel spread for a background pixel
HOLE_AREA = 1500
EDGE = 2
OUTLINE_LUM = 40.0


def die(msg):
    raise SystemExit("whitebg_cut: " + msg)


def lum(a):
    return a[..., 0] * 0.299 + a[..., 1] * 0.587 + a[..., 2] * 0.114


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


def flood(cand, seeds):
    """Connected part of `cand` reachable from any (y, x) seed (PIL's C flood fill)."""
    h, w = cand.shape
    img = Image.fromarray(np.where(cand, 255, 0).astype(np.uint8), "L").copy()  # writable copy
    for y, x in seeds:
        if img.getpixel((x, y)) == 255:
            ImageDraw.floodfill(img, (x, y), 128, thresh=0)
    return np.asarray(img) == 128


def cut(rgb, keep_holes=False, tol=TOL, hole_area=HOLE_AREA):
    """RGB uint8 array -> (RGBA uint8 array, info dict)."""
    a = rgb.astype(np.float64)
    h, w = a.shape[:2]
    border = np.concatenate([a[0], a[-1], a[:, 0], a[:, -1]])
    bg = np.median(border, axis=0)
    if bg.min() < 235:
        die("border median %s is not near-white: not a white-background master" % bg.tolist())
    diff = np.abs(a - bg).max(axis=2)
    spread = a.max(axis=2) - a.min(axis=2)
    cand = (diff <= tol) & (spread <= SAT)
    # pad so the flood starts from every border pixel at once
    padded = np.pad(cand, 1, constant_values=True)
    bgmask = flood(padded, [(0, 0)])[1:-1, 1:-1]
    holes = 0
    if not keep_holes:
        rest = cand & ~bgmask
        pure = diff <= 4
        work = rest.copy()
        ys, xs = np.nonzero(work[::6, ::6])
        for y, x in zip(ys * 6, xs * 6):
            if not work[y, x]:
                continue
            comp = flood(work, [(y, x)])
            work &= ~comp
            area = int(comp.sum())
            if area >= hole_area and pure[comp].mean() >= 0.95:
                bgmask |= comp
                holes += 1
    alpha = np.where(bgmask, 0.0, 1.0)
    band = dilate(bgmask, EDGE) & ~bgmask
    bglum = float(lum(bg))
    L = lum(a)
    grey = spread <= 40
    ea = np.clip((bglum - L) / max(1.0, bglum - OUTLINE_LUM), 0.0, 1.0)
    edge = band & grey
    alpha[edge] = ea[edge]
    alpha[alpha < 0.04] = 0.0
    out = np.zeros((h, w, 4), np.float64)
    with np.errstate(divide="ignore", invalid="ignore"):
        rec = (a - (1.0 - alpha[..., None]) * bg) / np.maximum(alpha[..., None], 1e-6)
    out[..., :3] = np.where(edge[..., None], np.clip(rec, 0, 255), a)
    out[..., 3] = alpha * 255.0
    out[alpha == 0] = 0
    rgba = np.round(out).astype(np.uint8)
    return rgba, {"bg": bg.tolist(), "cut": float(bgmask.mean()), "holes": holes}


def export(rgba, size, margin=0.06):
    """Fit the alpha bbox inside size (int N or (W, H)) minus the margin, centred, premultiplied."""
    tw, th = (size, size) if isinstance(size, int) else size
    im = Image.fromarray(rgba, "RGBA")
    box = im.getchannel("A").getbbox()
    if box is None:
        die("nothing left after the cut")
    im = im.crop(box)
    pad = round(min(tw, th) * margin)
    iw, ih = tw - 2 * pad, th - 2 * pad
    s = min(iw / im.width, ih / im.height)
    nw, nh = max(1, round(im.width * s)), max(1, round(im.height * s))
    small = im.convert("RGBa").resize((nw, nh), Image.LANCZOS).convert("RGBA")
    canvas = Image.new("RGBA", (tw, th), (0, 0, 0, 0))
    canvas.alpha_composite(small, ((tw - nw) // 2, (th - nh) // 2))
    a = np.asarray(canvas).copy()
    a[a[..., 3] == 0] = 0
    return Image.fromarray(a, "RGBA")


def parse_size(text):
    if isinstance(text, int):
        return text
    if "x" in str(text):
        w, h = str(text).lower().split("x")
        return (int(w), int(h))
    return int(text)


def run_one(src, out, size, keep_holes=False, margin=0.06):
    rgb = np.asarray(Image.open(src).convert("RGB"))
    rgba, info = cut(rgb, keep_holes)
    img = export(rgba, parse_size(size), margin)
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    img.save(out)
    print("CUT %s PASS: bg %s, cut %.1f%%, holes %d, %dx%d" % (
        os.path.basename(out), [round(v) for v in info["bg"]], info["cut"] * 100, info["holes"], img.width, img.height))
    return info


def selftest():
    import tempfile
    checks = []
    n = 300
    yy, xx = np.mgrid[0:n, 0:n]
    r = np.sqrt((xx - 150) ** 2 + (yy - 150) ** 2)
    img = np.full((n, n, 3), 254, np.uint8)
    ring = (r <= 110) & (r >= 50)
    outline = ((r > 110) & (r <= 116)) | ((r < 50) & (r >= 44))
    img[ring] = (40, 110, 230)
    img[outline] = (30, 30, 34)
    img[(r > 116) & (r <= 117.5)] = (140, 140, 142)  # anti-aliasing step into the white
    paper = (np.abs(xx - 150) < 8) & (np.abs(yy - 80) < 8)
    img[paper] = (246, 239, 225)  # off-white art inside the ring: must stay opaque
    rgba, info = cut(img)
    checks.append(("outside is transparent", rgba[5, 5, 3] == 0))
    checks.append(("the blue ring is opaque", rgba[150, 230, 3] == 255 and rgba[150, 230, 2] == 230))
    checks.append(("the enclosed white hole is cut", rgba[150, 150, 3] == 0 and info["holes"] == 1))
    checks.append(("off-white art stays", rgba[80, 150, 3] == 255))
    aa = rgba[150, 150 + 117]
    checks.append(("the AA step is half-transparent and dark (no white halo)", 0 < aa[3] < 255 and aa[0] < 90))
    keep, _ = cut(img, keep_holes=True)
    checks.append(("--keep-holes keeps the hole", keep[150, 150, 3] == 255))
    tmp = tempfile.mkdtemp(prefix="whitebg_cut_")
    out = os.path.join(tmp, "X_v1.png")
    Image.fromarray(img, "RGB").save(os.path.join(tmp, "m.png"))
    run_one(os.path.join(tmp, "m.png"), out, 128)
    e = Image.open(out)
    checks.append(("export is 128x128 RGBA", e.size == (128, 128) and e.mode == "RGBA"))
    checks.append(("export corners transparent", e.getpixel((0, 0))[3] == 0 and e.getpixel((127, 127))[3] == 0))
    run_one(os.path.join(tmp, "m.png"), out, "64x32")
    checks.append(("wide export keeps WxH", Image.open(out).size == (64, 32)))
    try:
        cut(np.full((20, 20, 3), 40, np.uint8))
        checks.append(("a dark-background file is refused", False))
    except SystemExit:
        checks.append(("a dark-background file is refused", True))
    ok = all(bool(g) for _, g in checks)
    for name, good in checks:
        print("%s: selftest %s" % ("PASS" if good else "FAIL", name))
    print("WHITEBG_CUT SELFTEST %s (%d checks)" % ("PASS" if ok else "FAIL", len(checks)))
    return ok


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("src", nargs="?")
    ap.add_argument("--out")
    ap.add_argument("--size", default="256")
    ap.add_argument("--keep-holes", action="store_true")
    ap.add_argument("--margin", type=float, default=0.06)
    ap.add_argument("--batch")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return 0 if selftest() else 1
    if a.batch:
        with io.open(a.batch, encoding="utf-8") as fh:
            spec = json.load(fh)
        for it in spec:
            run_one(it["src"], it["out"], it["size"], it.get("keepHoles", False), it.get("margin", a.margin))
        print("WHITEBG_CUT BATCH PASS: %d files" % len(spec))
        return 0
    if not (a.src and a.out):
        ap.error("need <master.png> --out <file> (or --batch / --selftest)")
    run_one(a.src, a.out, a.size, a.keep_holes, a.margin)
    return 0


if __name__ == "__main__":
    sys.exit(main())
