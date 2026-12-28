"""A small QR code writer (ISO/IEC 18004): text as bytes, error correction M, versions 1 to 10.
For the setup card's link, so that no outside service draws it and no package is needed."""

from __future__ import annotations

# version: (error words a block, [(blocks, data words each), ...]) for level M
_BLOCKS = {1: (10, [(1, 16)]), 2: (16, [(1, 28)]), 3: (26, [(1, 44)]), 4: (18, [(2, 32)]),
           5: (24, [(2, 43)]), 6: (16, [(4, 27)]), 7: (18, [(4, 31)]), 8: (22, [(2, 38), (2, 39)]),
           9: (22, [(3, 36), (2, 37)]), 10: (26, [(4, 43), (1, 44)])}
_ALIGN = {1: [], 2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30], 6: [6, 34], 7: [6, 22, 38],
          8: [6, 24, 42], 9: [6, 26, 46], 10: [6, 28, 50]}
_MASKS = (lambda r, c: (r + c) % 2, lambda r, c: r % 2, lambda r, c: c % 3, lambda r, c: (r + c) % 3,
          lambda r, c: (r // 2 + c // 3) % 2, lambda r, c: r * c % 2 + r * c % 3,
          lambda r, c: (r * c % 2 + r * c % 3) % 2, lambda r, c: ((r + c) % 2 + r * c % 3) % 2)

_EXP, _LOG = [0] * 512, [0] * 256
_x = 1
for _i in range(255):
    _EXP[_i], _LOG[_x] = _x, _i
    _x = (_x << 1) ^ (0x11D if _x & 0x80 else 0)
for _i in range(255, 512):
    _EXP[_i] = _EXP[_i - 255]


def _mul(a: int, b: int) -> int:
    return _EXP[_LOG[a] + _LOG[b]] if a and b else 0


def _error_words(data: list, n: int) -> list:
    gen = [1]
    for i in range(n):
        gen = [a ^ _mul(b, _EXP[i]) for a, b in zip(gen + [0], [0] + gen)]
    rest = list(data) + [0] * n
    for i in range(len(data)):
        f = rest[i]
        if f:
            for j, g in enumerate(gen):
                rest[i + j] ^= _mul(g, f)
    return rest[len(data):]


def _words(text: bytes) -> tuple:
    for v, (ec, groups) in _BLOCKS.items():
        room = sum(n * k for n, k in groups)
        head = 4 + (8 if v < 10 else 16)
        if head + 8 * len(text) <= 8 * room:
            break
    else:
        raise ValueError("the text is too long for a QR code")
    bits = "0100" + format(len(text), f"0{head - 4}b") + "".join(f"{b:08b}" for b in text)
    bits += "0" * min(4, 8 * room - len(bits))
    bits += "0" * (-len(bits) % 8)
    data = [int(bits[i:i + 8], 2) for i in range(0, len(bits), 8)]
    data += [(0xEC, 0x11)[i % 2] for i in range(room - len(data))]
    blocks, at = [], 0
    for n, k in groups:
        for _ in range(n):
            blocks.append(data[at:at + k])
            at += k
    errs = [_error_words(b, ec) for b in blocks]
    out = [b[i] for i in range(max(map(len, blocks))) for b in blocks if i < len(b)]
    return v, out + [e[i] for i in range(ec) for e in errs]


def _bch(v: int, poly: int, n: int) -> int:
    r = v << n
    while r.bit_length() > n:
        r ^= poly << (r.bit_length() - 1 - n)
    return v << n | r


def _penalty(m: list) -> int:
    n, score = len(m), 0
    lines = [*m, *map(list, zip(*m))]
    for line in lines:
        run, last = 0, None
        for x in [*line, None]:
            if x == last:
                run += 1
                continue
            score += run - 2 if run >= 5 else 0
            run, last = 1, x
        s = "".join("1" if x else "0" for x in line)
        for i in range(n - 10):
            score += 40 * (s[i:i + 11] in ("10111010000", "00001011101"))
    for r in range(n - 1):
        for c in range(n - 1):
            score += 3 * (m[r][c] == m[r][c + 1] == m[r + 1][c] == m[r + 1][c + 1])
    dark = 100 * sum(map(sum, m)) / n / n
    return score + 10 * int(abs(dark - 50) // 5)


def matrix(text: str, mask: int = -1) -> list:
    """Rows of 0 and 1, without the light border. `mask`: that one, not the best."""
    v, words = _words(text.encode("utf-8"))
    n = 17 + 4 * v
    m: list = [[None] * n for _ in range(n)]

    def put(r, c, x):
        if 0 <= r < n and 0 <= c < n:
            m[r][c] = int(x)
    for r0, c0 in ((0, 0), (0, n - 7), (n - 7, 0)):
        for r in range(-1, 8):
            for c in range(-1, 8):
                put(r0 + r, c0 + c, 0 <= r <= 6 and 0 <= c <= 6 and (
                    r in (0, 6) or c in (0, 6) or 2 <= r <= 4 and 2 <= c <= 4))
    for a in _ALIGN[v]:
        for b in _ALIGN[v]:
            if m[a][b] is None:                      # not over a corner's square
                for r in range(-2, 3):
                    for c in range(-2, 3):
                        put(a + r, b + c, max(abs(r), abs(c)) != 1)
    for i in range(8, n - 8):
        m[6][i] = m[i][6] = 1 - i % 2
    if v >= 7:
        info = _bch(v, 0x1F25, 12)
        for i in range(18):
            m[i // 3][n - 11 + i % 3] = m[n - 11 + i % 3][i // 3] = info >> i & 1

    def told(m, mask):                               # which mask, at level M (00), twice
        f = _bch(mask, 0x537, 10) ^ 0x5412
        for i in range(15):
            x = f >> i & 1
            m[(i if i < 6 else i + 1) if i < 8 else n - 15 + i][8] = x
            m[8][n - 1 - i if i < 8 else 7 if i == 8 else 14 - i] = x
        m[n - 8][8] = 1
    told(m, 0)
    free = [(r, c) for k, right in enumerate([*range(n - 1, 6, -2), *range(5, 0, -2)])
            for r in (range(n) if k % 2 else range(n - 1, -1, -1))
            for c in (right, right - 1) if m[r][c] is None]
    bits = [w >> (7 - i) & 1 for w in words for i in range(8)]
    bits += [0] * (len(free) - len(bits))
    best = None
    for k, f in enumerate(_MASKS):
        if mask not in (-1, k):
            continue
        t = [row[:] for row in m]
        for (r, c), b in zip(free, bits):
            t[r][c] = b ^ (f(r, c) == 0)
        told(t, k)
        p = _penalty(t)
        if best is None or p < best[0]:
            best = (p, t)
    return best[1]


def svg(text: str) -> str:
    """Dark on light, whatever the page's colours are: a camera needs that."""
    m = matrix(text)
    n = len(m) + 8
    d = "".join(f"M{c + 4} {r + 4}h1v1h-1z" for r, row in enumerate(m) for c, x in enumerate(row) if x)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {n} {n}" shape-rendering="crispEdges">'
            f'<rect width="{n}" height="{n}" fill="#fff"/><path d="{d}" fill="#000"/></svg>')
