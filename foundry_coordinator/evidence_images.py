"""Evidence pictures: which files count, and lossless WebP (v0.181.379).

A picture of a game screen takes about half the room as lossless WebP that it takes as PNG, with every
pixel the same. The name decides: a frame called x.webp is written as WebP, one called x.png as PNG.
Claude's and OpenAI's APIs read WebP; a local model server may not (llama.cpp's reader depends on how it
was built). So a model is always sent a PNG or a JPEG: `for_model` unpacks a WebP file just before it is sent."""
from __future__ import annotations

import io
import struct

EXT = (".png", ".jpg", ".jpeg", ".webp")
MAX_PIXELS = 40_000_000
SEND_MAX = 8_000_000              # the most a review sends of one picture; a larger one goes as JPEG


def mime(blob: bytes) -> str:
    """'' for anything but a PNG, JPEG or WebP picture."""
    if blob[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if blob[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    return "image/webp" if blob[:4] == b"RIFF" and blob[8:12] == b"WEBP" else ""


def webp_info(blob: bytes) -> dict:
    """{width, height, complete, reason} of a WebP file, without a decoder."""
    out = {"width": None, "height": None, "complete": False, "reason": ""}
    if len(blob) < 20 or len(blob) < struct.unpack("<I", blob[4:8])[0] + 8:
        return {**out, "reason": "truncated (partial write)"}
    pos, end, seen = 12, struct.unpack("<I", blob[4:8])[0] + 8, False
    while pos + 8 <= end:
        kind, n = blob[pos:pos + 4], struct.unpack("<I", blob[pos + 4:pos + 8])[0]
        body = blob[pos + 8:pos + 8 + n]
        if len(body) < n:
            return {**out, "reason": f"truncated in chunk {kind.decode('latin-1')}"}
        if kind == b"VP8X" and n >= 10:
            out["width"] = int.from_bytes(body[4:7], "little") + 1
            out["height"] = int.from_bytes(body[7:10], "little") + 1
        elif kind == b"VP8L" and n >= 5 and body[0] == 0x2F:
            bits, seen = int.from_bytes(body[1:5], "little"), True
            out["width"], out["height"] = out["width"] or (bits & 0x3FFF) + 1, out["height"] or (bits >> 14 & 0x3FFF) + 1
        elif kind == b"VP8 " and n >= 10 and body[3:6] == b"\x9d\x01\x2a":
            w, h = struct.unpack("<HH", body[6:10])
            seen, out["width"], out["height"] = True, out["width"] or w & 0x3FFF, out["height"] or h & 0x3FFF
        pos += 8 + n + (n & 1)
    out["complete"] = bool(seen and out["width"] and out["height"])
    return {**out, "reason": "" if out["complete"] else "no picture in it"}


class Unreadable(ValueError):
    """A frame no model can be sent."""


def as_sent(frames: list) -> list:
    """[(path, kind, file)] as a model is sent them: made just before the call, because unpacking a
    large WebP frame takes a tenth of a second."""
    out = []
    for rel, _, blob in frames:
        kind, blob = for_model(blob)
        if not kind:
            raise Unreadable(f"{rel} is not a readable PNG, JPEG or WebP frame")
        out.append((rel, kind, blob))
    return out


def weight(blob: bytes) -> int:
    """About how many bytes of a request a frame takes: lossless WebP is half the size of its PNG."""
    return len(blob) * (2 if mime(blob) == "image/webp" else 1)


def readable(blob: bytes) -> str:
    """Its kind, '' for no picture or one that is cut off (without unpacking it)."""
    kind = mime(blob)
    return "" if kind == "image/webp" and not webp_info(blob)["complete"] else kind


def _open(blob: bytes):
    from PIL import Image
    im = Image.open(io.BytesIO(blob))
    if im.width * im.height > MAX_PIXELS:
        raise ValueError(f"{im.width}x{im.height} is too large a picture")
    return im


def to_webp(png: bytes) -> bytes:
    """The PNG as lossless WebP. Read back and compared: every pixel is the same, or ValueError."""
    im = _open(png)
    # (Pillow opens a colour PNG with 16 bits as one with 8: the header says what it is)
    if im.mode not in ("1", "L", "LA", "P", "RGB", "RGBA") or png[24:25] == b"\x10":
        raise ValueError(f"a picture of kind {im.mode}, {png[24]} bits a colour, does not fit in WebP without a loss")
    im = im.convert("RGBA" if "A" in im.mode or "transparency" in im.info else "RGB")
    out = io.BytesIO()
    im.save(out, "WEBP", lossless=True, exact=True, quality=80, method=4)
    if _open(out.getvalue()).convert(im.mode).tobytes() != im.tobytes():
        raise ValueError("the WebP picture is not the same as the PNG")
    return out.getvalue()


def for_model(blob: bytes) -> tuple:
    """(mime, bytes) a model can be sent: a PNG or JPEG as it is, a WebP as PNG. ("", b"") when it
    is no such picture or cannot be read here."""
    kind = mime(blob)
    if kind != "image/webp":
        return (kind, blob) if kind else ("", b"")
    try:
        im, out = _open(blob), io.BytesIO()
        im.save(out, "PNG", compress_level=6)
        if out.tell() <= SEND_MAX:
            return "image/png", out.getvalue()
        out = io.BytesIO()
        im.convert("RGB").save(out, "JPEG", quality=92)
        return "image/jpeg", out.getvalue()
    except Exception:                                             # noqa: BLE001 (damaged, or no Pillow)
        return "", b""
