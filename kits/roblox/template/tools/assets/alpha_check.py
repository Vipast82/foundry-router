#!/usr/bin/env python
"""alpha_check.py — check a transparent PNG for halos, missing alpha and (badges) circle overflow.

Usage
  python tools/assets/alpha_check.py <png> [<png> ...] [--circle] [--min-size N] [--out-dir DIR]
  python tools/assets/alpha_check.py --selftest

For each PNG it writes <name>.check.png (the image on a DARK tile and a LIGHT tile side by
side; with --circle a red ring shows the inner 90 % circle Roblox keeps) and prints one
PASS/FAIL line per check, then "ALPHA_CHECK <file> PASS|FAIL". Exit code 1 if any file fails.

Checks
  size        : width/height >= --min-size (default 64) and square when --circle
  alpha       : the image has an alpha channel and at least 1 % fully transparent pixels
  halo        : semi-transparent edge pixels that are near-white (the classic white-background
                fringe) are <= 3 % of all edge pixels  (edge = 0 < alpha < 255)
  circle      : (--circle only) no pixel with alpha > 8 outside the full circle of
                radius 0.5*min(w,h) (Roblox crops it away)
  INFO lines (never fail): near-black low-alpha edge share (thick dark outlines are part of the
                style lock, so this is only a hint) and, with --circle, the share of opaque pixels
                in the outer 10 % ring (a rim/frame belongs there; the EMBLEM must sit inside the
                yellow ring of the .check.png — judge that with vision).
Then OPEN the .check.png with vision (AGENT_RULES.md, Numbers before pixels): the numbers catch fringes, your eyes catch the rest.
"""
import argparse
import os
import sys

import numpy as np
from PIL import Image, ImageDraw

DARK = (24, 24, 28, 255)
LIGHT = (235, 235, 235, 255)
HALO_MAX = 0.03


def analyse(path, circle=False, min_size=64):
    """Return (results, rgba_image). results = list of (name, ok, detail)."""
    im = Image.open(path)
    has_alpha = im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info)
    rgba = im.convert("RGBA")
    a = np.asarray(rgba).astype(np.int32)
    h, w = a.shape[:2]
    alpha = a[:, :, 3]
    rgb = a[:, :, :3]
    res = []

    ok_size = w >= min_size and h >= min_size and (not circle or w == h)
    res.append(("size", ok_size, f"{w}x{h}" + (" (badge must be square)" if circle and w != h else "")))

    transparent = float((alpha == 0).mean())
    res.append(("alpha", has_alpha and transparent >= 0.01,
                f"mode={im.mode} transparent={transparent * 100:.1f}%"))

    edge = (alpha > 0) & (alpha < 255)
    n_edge = int(edge.sum())
    lum = rgb.mean(axis=2)
    sat = rgb.max(axis=2) - rgb.min(axis=2)
    whiteish = edge & (lum > 225) & (sat < 30)
    blackish = edge & (lum < 25)
    halo = (whiteish.sum() / n_edge) if n_edge else 0.0
    dark = (blackish.sum() / n_edge) if n_edge else 0.0
    res.append(("halo", halo <= HALO_MAX, f"near-white edge px {halo * 100:.2f}% of {n_edge} (max {HALO_MAX * 100:.0f}%)"))
    # Thick dark outlines are part of the style lock, so a dark fringe is only reported when
    # the edge is ALSO mostly very low alpha (a matte, not an outline).
    lowa = edge & (alpha < 96)
    dark_matte = (blackish & lowa).sum() / n_edge if n_edge else 0.0
    res.append(("dark-edge", None,
                f"near-black low-alpha edge px {dark_matte * 100:.2f}% (all near-black edge {dark * 100:.1f}%) — outline AA is normal"))

    if circle:
        yy, xx = np.mgrid[0:h, 0:w]
        cx, cy = (w - 1) / 2.0, (h - 1) / 2.0
        r = np.sqrt((xx - cx) ** 2 + (yy - cy) ** 2)
        R = min(w, h) / 2.0
        outside = (r > R) & (alpha > 8)
        ring = (r > 0.9 * R) & (r <= R) & (alpha > 128)
        opaque = int((alpha > 128).sum()) or 1
        ring_frac = ring.sum() / opaque
        res.append(("circle", outside.sum() == 0, f"px outside the crop circle={int(outside.sum())} (must be 0)"))
        res.append(("ring", None, f"opaque px in the outer 10% ring={ring_frac * 100:.2f}% — rim OK there, emblem must be inside the yellow ring"))
    # numpy bools are not `False`, so normalise (None = INFO line)
    res = [(n, None if g is None else bool(g), d) for n, g, d in res]
    return res, rgba


def write_check(rgba, out_path, circle=False):
    w, h = rgba.size
    sheet = Image.new("RGBA", (w * 2, h))
    sheet.paste(Image.new("RGBA", (w, h), DARK), (0, 0))
    sheet.paste(Image.new("RGBA", (w, h), LIGHT), (w, 0))
    sheet.alpha_composite(rgba, (0, 0))
    sheet.alpha_composite(rgba, (w, 0))
    if circle:
        d = ImageDraw.Draw(sheet)
        R = min(w, h) / 2.0
        for ox in (0, w):
            for frac, col in ((1.0, (255, 60, 60, 255)), (0.9, (255, 200, 0, 255))):
                rr = R * frac
                d.ellipse([ox + w / 2 - rr, h / 2 - rr, ox + w / 2 + rr, h / 2 + rr], outline=col, width=2)
    sheet.convert("RGB").save(out_path)


def check_file(path, circle, min_size, out_dir):
    res, rgba = analyse(path, circle, min_size)
    base = os.path.splitext(os.path.basename(path))[0] + ".check.png"
    out = os.path.join(out_dir or os.path.dirname(os.path.abspath(path)), base)
    write_check(rgba, out, circle)
    ok = all(r[1] is not False for r in res)
    for name, good, detail in res:
        tag = "INFO" if good is None else ("PASS" if good else "FAIL")
        print(f"{tag}: {os.path.basename(path)} {name} — {detail}")
    print(f"ALPHA_CHECK {path} {'PASS' if ok else 'FAIL'} (view: {out})")
    return ok


def selftest():
    import tempfile
    tmp = tempfile.mkdtemp(prefix="alpha_check_")
    n = 256
    yy, xx = np.mgrid[0:n, 0:n]
    r = np.sqrt((xx - 127.5) ** 2 + (yy - 127.5) ** 2)

    def disc(radius, fringe_rgb):
        img = np.zeros((n, n, 4), np.uint8)
        inside = r <= radius - 1
        img[inside] = (200, 80, 30, 255)
        band = (r > radius - 1) & (r <= radius + 1)
        img[band, :3] = fringe_rgb
        img[band, 3] = 128
        return img

    cases = [
        ("good.png", disc(100, (200, 80, 30)), True, False),     # clean edge, inside 90 %
        ("halo.png", disc(100, (250, 250, 250)), False, False),  # white fringe
        ("big.png", disc(140, (200, 80, 30)), False, True),      # spills past the crop circle
        ("opaque.png", np.dstack([np.full((n, n, 3), 120, np.uint8), np.full((n, n), 255, np.uint8)]), False, True),
    ]
    all_ok = True
    for name, arr, expect_pass, circle in cases:
        p = os.path.join(tmp, name)
        Image.fromarray(arr, "RGBA").save(p)
        res, rgba = analyse(p, circle=circle or name == "good.png")
        got = all(x[1] is not False for x in res)
        good = got == expect_pass
        all_ok &= good
        print(f"{'PASS' if good else 'FAIL'}: selftest {name} expected {'PASS' if expect_pass else 'FAIL'} got {'PASS' if got else 'FAIL'}")
    write_check(rgba, os.path.join(tmp, "x.check.png"), True)
    print(f"ALPHA_CHECK SELFTEST {'PASS' if all_ok else 'FAIL'} ({tmp})")
    return all_ok


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("files", nargs="*")
    ap.add_argument("--circle", action="store_true", help="badge mode: square + Roblox circle crop checks")
    ap.add_argument("--min-size", type=int, default=64)
    ap.add_argument("--out-dir")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return 0 if selftest() else 1
    if not a.files:
        ap.error("give at least one PNG (or --selftest)")
    ok = True
    for f in a.files:
        ok &= check_file(f, a.circle, a.min_size, a.out_dir)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
