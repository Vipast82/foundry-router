#!/usr/bin/env python3
"""outline.py - read big files cheaply (AGENT_RULES §34, PB9).

Instead of reading a 1,000-line service whole (24k chars into context, every time), get its
map first, then read only the lines you need.

Usage (repo root):
  py -3 tools\\guard\\outline.py src\\server\\Services\\HeroService.lua          # map: functions/sections + line numbers
  py -3 tools\\guard\\outline.py <file> --range 120:180                        # lines 120..180 with numbers
  py -3 tools\\guard\\outline.py <file> --grep "TrySpend" [--context 3]        # matching lines +- context
  py -3 tools\\guard\\outline.py <file> --exact "text to find"                 # is this exact text in the file? (pre-edit anchor check)
  py -3 tools\\guard\\outline.py --selftest

Every output starts with:  FILE <path> lines=<n> sha=<10 hex> eol=<LF|CRLF|mixed>
Same sha as your last look = the file has NOT changed: don't read it again.
"""
import argparse
import os
import re
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import guardlib as G  # noqa: E402

PATTERNS = {
    "lua": [
        (re.compile(r"^\s*(local\s+)?function\s+([\w.:]+)\s*\("), "fn"),
        (re.compile(r"^\s*([\w.]+)\s*=\s*function\s*\("), "fn"),
        (re.compile(r"^\s*--\s*(=+|-{3,}|#+)\s*\S"), "section"),
        (re.compile(r"^\s*--\[\[\s*\S"), "section"),
        (re.compile(r"^return\s+\w+"), "return"),
    ],
    "md": [(re.compile(r"^#{1,4}\s+\S"), "h")],
    "ps1": [(re.compile(r"^\s*function\s+[\w-]+", re.I), "fn"), (re.compile(r"^\s*#\s*(=+|-{3,})"), "section"),
            (re.compile(r"^\s*param\s*\(", re.I), "param")],
    "py": [(re.compile(r"^\s*(async\s+)?def\s+\w+"), "fn"), (re.compile(r"^\s*class\s+\w+"), "class"),
           (re.compile(r"^#\s*-{3,}"), "section")],
    "json": [(re.compile(r'^\s{0,4}"[^"]+"\s*:\s*[\[{]'), "key")],
}
EXT = {".lua": "lua", ".luau": "lua", ".md": "md", ".ps1": "ps1", ".psm1": "ps1", ".py": "py", ".json": "json"}


def load(path):
    with open(path, "rb") as f:
        raw = f.read()
    crlf = raw.count(b"\r\n")
    lf = raw.count(b"\n")
    eol = "LF" if crlf == 0 else ("CRLF" if crlf == lf else "mixed")
    text = raw.decode("utf-8", errors="replace").replace("\r\n", "\n")
    return text.split("\n"), eol


def header(path, lines, eol):
    n = len(lines) - (1 if lines and lines[-1] == "" else 0)
    return "FILE %s lines=%d sha=%s eol=%s" % (G.rel(path), n, G.sha_short(path), eol)


WIDTH = 300  # memory/plan lines can run to 6 KB each and flood the context


def clip(line, width):
    """Cut a long line at width chars and say how much was cut (--width 0 = never cut)."""
    if width and len(line) > width:
        return "%s ...[+%d chars; --width 0 for all]" % (line[:width], len(line) - width)
    return line


def outline(path, lines):
    kind = EXT.get(os.path.splitext(path)[1].lower())
    pats = PATTERNS.get(kind, [])
    out = []
    for i, line in enumerate(lines, 1):
        for rx, tag in pats:
            if rx.search(line):
                out.append("%5d  %-7s %s" % (i, tag, line.strip()[:120]))
                break
    if not pats:
        step = max(1, len(lines) // 40)
        out = ["%5d  %s" % (i, l[:120]) for i, l in enumerate(lines, 1) if (i - 1) % step == 0 and l.strip()]
        out.insert(0, "(no outline rules for this type - sampled every %d lines)" % step)
    return out


def main(argv=None):
    G.force_utf8_stdout()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("file", nargs="?")
    ap.add_argument("--range")
    ap.add_argument("--grep")
    ap.add_argument("--exact")
    ap.add_argument("--context", type=int, default=2)
    ap.add_argument("--max", type=int, default=160, help="max lines printed (default 160)")
    ap.add_argument("--width", type=int, default=WIDTH,
                    help="cut printed lines at this many chars, with a marker (default %d; 0 = no limit)" % WIDTH)
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args(argv)
    if a.selftest:
        return selftest()
    if not a.file:
        ap.print_help()
        return 2
    path = a.file if os.path.isabs(a.file) else os.path.join(G.ROOT, a.file)
    if not os.path.isfile(path):
        print("FILE %s NOT FOUND" % a.file)
        return 1
    lines, eol = load(path)
    print(header(path, lines, eol))
    printed = 0
    if a.range:
        m = re.match(r"^(\d+)\s*[:\-]\s*(\d+)$", a.range)
        if not m:
            print("bad --range, use a:b")
            return 2
        lo, hi = int(m.group(1)), int(m.group(2))
        if hi - lo + 1 > a.max:
            print("NOTE range clipped to %d lines (--max)" % a.max)
            hi = lo + a.max - 1
        for i in range(max(1, lo), min(len(lines), hi) + 1):
            print("%5d | %s" % (i, clip(lines[i - 1], a.width)))
        return 0
    if a.exact is not None:
        needle = a.exact.replace("\r\n", "\n")
        text = "\n".join(lines)
        n = text.count(needle)
        print("EXACT count=%d%s" % (n, "" if n == 1 else ("  (0 = your old_text will fail)" if n == 0 else "  (>1 = old_text not unique; add a neighbouring line)")))
        if n:
            at = text[: text.index(needle)].count("\n") + 1
            print("EXACT first match at line %d" % at)
        return 0 if n == 1 else 1
    if a.grep:
        rx = re.compile(a.grep)
        hits = [i for i, l in enumerate(lines, 1) if rx.search(l)]
        print("GREP %r hits=%d" % (a.grep, len(hits)))
        shown = set()
        for h in hits:
            for i in range(max(1, h - a.context), min(len(lines), h + a.context) + 1):
                if i in shown:
                    continue
                if printed >= a.max:
                    print("... (stopped at --max %d lines)" % a.max)
                    return 0
                shown.add(i)
                print("%5d%s %s" % (i, ">" if i == h else "|", clip(lines[i - 1], a.width)))
                printed += 1
            print("  --")
        return 0
    items = outline(path, lines)
    for line in items[: a.max]:
        print(line)
    if len(items) > a.max:
        print("... %d more (use --grep)" % (len(items) - a.max))
    return 0


def selftest():
    ok = True
    d = tempfile.mkdtemp(prefix="guard_ol_")
    p = os.path.join(d, "T.lua")
    with open(p, "wb") as f:
        f.write(b"--!nonstrict\r\nlocal M = {}\r\n-- ===== section A\r\nfunction M:Start()\r\n\treturn 1\r\nend\r\n"
                b"local function helper(x)\r\n\treturn x\r\nend\r\nM.cb = function(a)\r\nend\r\nreturn M\r\n")
    lines, eol = load(p)
    items = outline(p, lines)
    checks = [
        ("eol CRLF", eol == "CRLF"),
        ("outline finds M:Start", any("M:Start" in i for i in items)),
        ("outline finds helper", any("helper" in i for i in items)),
        ("outline finds M.cb", any("M.cb" in i for i in items)),
        ("outline finds section", any("section" in i for i in items)),
        ("exact unique -> 0", main([p, "--exact", "function M:Start()"]) == 0),
        ("exact missing -> 1", main([p, "--exact", "function M:Stop()"]) == 1),
        ("clip long line with a marker", clip("x" * 500, 300) == "x" * 300 + " ...[+200 chars; --width 0 for all]"),
        ("clip off with width 0", clip("x" * 500, 0) == "x" * 500),
        ("short line unchanged", clip("abc", 300) == "abc"),
    ]
    for name, good in checks:
        print("SELFTEST %s %s" % ("PASS" if good else "FAIL", name))
        ok = ok and good
    print("SELFTEST outline %s" % ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
