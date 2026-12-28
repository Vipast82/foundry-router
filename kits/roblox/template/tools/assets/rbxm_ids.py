#!/usr/bin/env python3
"""List the asset ids inside binary .rbxm files without Studio.

  python tools/assets/rbxm_ids.py <file.rbxm> [more ...]   one line per file
  python tools/assets/rbxm_ids.py --json <out.json>        every assets/roblox/**/*.rbxm
  python tools/assets/rbxm_ids.py --selftest

Per file: the sorted sets of MeshId, TextureID and Decal.Texture ids (digits only).
A Studio check in the game is the proof; this is the fast filter.
"""
import json
import re
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MAGIC = b"<roblox!\x89\xff\x0d\x0a\x1a\x0a"
ID_RE = re.compile(rb"(?:rbxassetid://|asset/?\?id=)(\d{6,})")
PROPS = {b"MeshId": "mesh", b"MeshContent": "mesh", b"TextureID": "texture", b"TextureContent": "texture", b"Texture": "decal", b"SurfaceAppearance": "sa"}


def lz4_block(src, size):
    out = bytearray()
    i = 0
    n = len(src)
    while i < n:
        token = src[i]
        i += 1
        lit = token >> 4
        if lit == 15:
            while True:
                b = src[i]
                i += 1
                lit += b
                if b != 255:
                    break
        out += src[i : i + lit]
        i += lit
        if i >= n:
            break
        off = src[i] | (src[i + 1] << 8)
        i += 2
        ml = token & 15
        if ml == 15:
            while True:
                b = src[i]
                i += 1
                ml += b
                if b != 255:
                    break
        ml += 4
        start = len(out) - off
        for k in range(ml):
            out.append(out[start + k])
    if len(out) != size:
        raise ValueError("lz4 size mismatch %d != %d" % (len(out), size))
    return bytes(out)


def chunks(data):
    if not data.startswith(MAGIC):
        raise ValueError("not a binary rbxm")
    pos = 32
    while pos + 16 <= len(data):
        name = data[pos : pos + 4]
        clen, ulen, _ = struct.unpack_from("<III", data, pos + 4)
        pos += 16
        if clen == 0:
            body = data[pos : pos + ulen]
            pos += ulen
        else:
            body = lz4_block(data[pos : pos + clen], ulen)
            pos += clen
        yield name.rstrip(b"\0"), body
        if name.startswith(b"END"):
            break


def ids_of(data):
    res = {"mesh": set(), "texture": set(), "decal": set()}
    for name, body in chunks(data):
        if name != b"PROP" or len(body) < 8:
            continue
        nlen = struct.unpack_from("<I", body, 4)[0]
        prop = body[8 : 8 + nlen]
        kind = PROPS.get(prop)
        if kind in res:
            for m in ID_RE.finditer(body[8 + nlen :]):
                res[kind].add(m.group(1).decode())
    return {k: sorted(v) for k, v in res.items()}


def scan():
    out = {}
    for p in sorted((ROOT / "assets" / "roblox").rglob("*.rbxm")):
        rel = p.relative_to(ROOT / "assets" / "roblox").as_posix()
        if rel.startswith("MaterialService/"):
            continue
        try:
            out[p.stem] = {"file": rel, **ids_of(p.read_bytes())}
        except Exception as exc:
            out[p.stem] = {"file": rel, "error": str(exc)}
    return out


def selftest():
    sample = bytes([0x50]) + b"hello" + bytes([0x05, 0x00])
    try:
        got = lz4_block(sample, 9)
        assert got == b"hellohell", got
    except Exception as exc:
        print("FAIL: lz4 round: %s" % exc)
        return 1
    print("PASS: lz4 overlapped match")
    try:
        lz4_block(sample, 3)
    except ValueError:
        print("PASS: lz4 size mismatch is caught (negative control)")
    else:
        print("FAIL: lz4 size mismatch not caught")
        return 1
    res = scan()
    bad = [k for k, v in res.items() if "error" in v]
    if not res:
        print("INFO: no assets/roblox/**/*.rbxm yet: the scan half is skipped")
        print("RBXM_IDS SELFTEST PASS")
        return 0
    if bad:
        print("FAIL: scan errors %s" % bad[:5])
        return 1
    print("PASS: scan decoded %d files" % len(res))
    print("RBXM_IDS SELFTEST PASS")
    return 0


def main(argv):
    if argv[:1] == ["--selftest"]:
        return selftest()
    if argv[:1] == ["--json"]:
        Path(argv[1]).parent.mkdir(parents=True, exist_ok=True)
        Path(argv[1]).write_text(json.dumps(scan(), indent=1, sort_keys=True), encoding="utf-8")
        return 0
    for a in argv:
        print(Path(a).stem, json.dumps(ids_of(Path(a).read_bytes())))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
