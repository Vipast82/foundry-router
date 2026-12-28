#!/usr/bin/env python
"""mask_alpha.py — turn a white-on-black particle mask into a white texture with alpha.

For particle masks: an image order (e.g. from ChatGPT or Media_Gen) often
delivers particle textures as pure white shapes on pure black. Brightness is opacity, the game
tints the particle in code, so the export is RGB white everywhere with alpha from luminance.
Python 3.10+, Pillow, numpy. Deterministic; no network.

Usage
  python tools/assets/mask_alpha.py <mask.png> --out <ID>_v1.png --size 256 [--size 128x256]
                                    [--mode fit|grid|stretch] [--grid 2] [--floor 3]
                                    [--margin 0.04] [--guard 0.015]
  python tools/assets/mask_alpha.py --batch <spec.json>   # [{"src","out","size","mode"?,"grid"?}]
  python tools/assets/mask_alpha.py --selftest

Steps
  1. lum = mean of R, G, B (the masks are grey; channel differences of a few levels are noise).
  2. alpha = clip((lum - floor) / (255 - floor), 0, 1): the generator leaves 0-2 in the black,
     --floor removes that without hard-thresholding the soft grey falloff.
  3. The border of the source must be dark (mean <= 40) unless --mode stretch (the screen-edge
     vignette reaches the border on purpose); a white-background file is refused.
  4. --mode grid (2x2 flipbook sheets): the whole image is kept so the cells stay aligned; alpha is
     zeroed within --guard (share of a cell) of every cell edge and feathered over the next
     --guard, so no shape bleeds into its neighbour's frame. Then resized to the target.
     --mode fit (single shapes): crop to the alpha bounding box, fit inside the target minus
     --margin on each side keeping aspect, centre on a clear canvas.
     --mode stretch: resize the whole image to the target (aspect may change).
  5. Resize the alpha channel with LANCZOS; RGB is white. Saves RGBA PNG.
Prints MASK <out> PASS with the export size and the share of the texture that is visible.
"""
import argparse
import io
import json
import os
import sys

import numpy as np
from PIL import Image


def parse_size(s):
    s = str(s).lower()
    if "x" in s:
        w, h = s.split("x")
        return int(w), int(h)
    return int(s), int(s)


def to_alpha(rgb, floor=3.0):
    lum = rgb[..., :3].astype(np.float64).mean(axis=2)
    return np.clip((lum - floor) / (255.0 - floor), 0.0, 1.0)


def border_mean(a, frac=0.02):
    h, w = a.shape
    b = max(2, int(min(w, h) * frac))
    return float(np.concatenate([a[:b].ravel(), a[-b:].ravel(), a[:, :b].ravel(), a[:, -b:].ravel()]).mean())


def grid_guard(alpha, n=2, guard=0.015):
    h, w = alpha.shape
    ch, cw = h / n, w / n
    g = max(1.0, guard * min(ch, cw))
    yy = np.arange(h, dtype=np.float64)
    xx = np.arange(w, dtype=np.float64)
    # distance to the nearest cell edge (including the outer border)
    dy = np.minimum(yy % ch, ch - (yy % ch))
    dx = np.minimum(xx % cw, cw - (xx % cw))
    d = np.minimum(dy[:, None], dx[None, :])
    m = np.clip((d - g) / g, 0.0, 1.0)
    return alpha * m


def resize_alpha(alpha, size):
    im = Image.fromarray(np.round(alpha * 255).astype(np.uint8), "L")
    return np.asarray(im.resize(size, Image.LANCZOS)).astype(np.float64) / 255.0


def fit(alpha, size, margin=0.04, thresh=0.01):
    ys, xs = np.where(alpha > thresh)
    if len(ys) == 0:
        raise SystemExit("mask_alpha: empty mask (nothing above the floor)")
    crop = alpha[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
    tw, th = size
    mw, mh = tw * (1 - 2 * margin), th * (1 - 2 * margin)
    k = min(mw / crop.shape[1], mh / crop.shape[0])
    nw, nh = max(1, int(round(crop.shape[1] * k))), max(1, int(round(crop.shape[0] * k)))
    small = resize_alpha(crop, (nw, nh))
    out = np.zeros((th, tw))
    x0, y0 = (tw - nw) // 2, (th - nh) // 2
    out[y0:y0 + nh, x0:x0 + nw] = small
    return out


def convert(rgb, size, mode="fit", grid=2, floor=3.0, margin=0.04, guard=0.015):
    a = to_alpha(rgb, floor)
    if mode != "stretch" and border_mean(a) > 40 / 255.0:
        raise SystemExit("mask_alpha: the border is bright (a white-background file?); masks are white on black")
    if mode == "grid":
        a = resize_alpha(grid_guard(a, grid, guard), size)
    elif mode == "stretch":
        a = resize_alpha(a, size)
    else:
        a = fit(a, size, margin)
    a = np.clip(a, 0.0, 1.0)
    out = np.zeros((size[1], size[0], 4), np.uint8)
    out[..., :3] = 255
    out[..., 3] = np.round(a * 255).astype(np.uint8)
    return out


def run_one(src, out, size, mode="fit", grid=2, floor=3.0, margin=0.04, guard=0.015):
    rgb = np.asarray(Image.open(src).convert("RGB"))
    size = parse_size(size)
    rgba = convert(rgb, size, mode, grid, floor, margin, guard)
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    Image.fromarray(rgba, "RGBA").save(out)
    vis = float((rgba[..., 3] > 8).mean())
    print("MASK %s PASS: %s %dx%d, visible %.1f%%" % (os.path.basename(out), mode, size[0], size[1], vis * 100))
    return rgba


def selftest():
    import tempfile
    checks = []
    n = 400
    yy, xx = np.mgrid[0:n, 0:n]
    r = np.sqrt((xx - 200) ** 2 + (yy - 200) ** 2)
    lum = np.clip(255 * (1 - (r - 60) / 40), 0, 255)  # solid disc r<60, soft edge to r=100
    lum = np.maximum(lum, 2)  # generator floor noise in the black
    img = np.repeat(lum[..., None], 3, axis=2).astype(np.uint8)
    a = to_alpha(img)
    checks.append(("centre is solid", a[200, 200] == 1.0))
    checks.append(("black floor noise is clear", a[5, 5] == 0.0))
    checks.append(("soft edge is partial", 0.2 < a[200, 280] < 0.8))
    o = convert(img, (128, 128), "fit")
    checks.append(("fit export is 128x128 white RGBA", o.shape == (128, 128, 4) and o[..., :3].min() == 255))
    checks.append(("fit keeps clear corners", o[0, 0, 3] == 0 and o[127, 127, 3] == 0))
    checks.append(("fit centre is solid", o[64, 64, 3] > 240))
    # grid: a bright pixel line on the cell boundary must be removed, the cell centres kept
    g = np.zeros((n, n, 3), np.uint8)
    for cy in (100, 300):
        for cx in (100, 300):
            g[(np.sqrt((xx - cx) ** 2 + (yy - cy) ** 2) < 40)] = 255
    g[:, 198:202] = 200  # a stray streak across the vertical gutter
    ga = grid_guard(to_alpha(g), 2, 0.015)
    checks.append(("grid guard clears the gutter", ga[:, 196:204].max() == 0.0))
    checks.append(("grid guard keeps the cells", ga[100, 100] == 1.0 and ga[300, 300] == 1.0))
    go = convert(g, (256, 256), "grid")
    checks.append(("grid export keeps the 2x2 layout", go[64, 64, 3] > 240 and go[192, 192, 3] > 240 and go[128, 128, 3] == 0))
    wide = convert(img, (256, 64), "fit")
    checks.append(("fit into 256x64 keeps WxH", wide.shape[:2] == (64, 256)))
    v = np.zeros((100, 150, 3), np.uint8)
    v[:5] = 255
    checks.append(("stretch accepts a bright border", convert(v, (64, 32), "stretch").shape[:2] == (32, 64)))
    try:
        convert(np.full((50, 50, 3), 250, np.uint8), (32, 32), "fit")
        checks.append(("a white-background file is refused", False))
    except SystemExit:
        checks.append(("a white-background file is refused", True))
    tmp = tempfile.mkdtemp(prefix="mask_alpha_")
    Image.fromarray(img, "RGB").save(os.path.join(tmp, "m.png"))
    run_one(os.path.join(tmp, "m.png"), os.path.join(tmp, "X_v1.png"), "64")
    e = Image.open(os.path.join(tmp, "X_v1.png"))
    checks.append(("file export is 64x64 RGBA", e.size == (64, 64) and e.mode == "RGBA"))
    ok = all(bool(c) for _, c in checks)
    for name, good in checks:
        print("%s: selftest %s" % ("PASS" if good else "FAIL", name))
    print("MASK_ALPHA SELFTEST %s (%d checks)" % ("PASS" if ok else "FAIL", len(checks)))
    return ok


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("src", nargs="?")
    ap.add_argument("--out")
    ap.add_argument("--size", default="256")
    ap.add_argument("--mode", choices=["fit", "grid", "stretch"], default="fit")
    ap.add_argument("--grid", type=int, default=2)
    ap.add_argument("--floor", type=float, default=3.0)
    ap.add_argument("--margin", type=float, default=0.04)
    ap.add_argument("--guard", type=float, default=0.015)
    ap.add_argument("--batch")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return 0 if selftest() else 1
    if a.batch:
        with io.open(a.batch, encoding="utf-8") as fh:
            spec = json.load(fh)
        for it in spec:
            run_one(it["src"], it["out"], it["size"], it.get("mode", "fit"), it.get("grid", a.grid),
                    it.get("floor", a.floor), it.get("margin", a.margin), it.get("guard", a.guard))
        print("MASK_ALPHA BATCH PASS: %d files" % len(spec))
        return 0
    if not (a.src and a.out):
        ap.error("need <mask.png> --out <file> (or --batch / --selftest)")
    run_one(a.src, a.out, a.size, a.mode, a.grid, a.floor, a.margin, a.guard)
    return 0


if __name__ == "__main__":
    sys.exit(main())
