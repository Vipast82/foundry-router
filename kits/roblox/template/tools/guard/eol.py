#!/usr/bin/env python3
"""eol.py - find and undo whole-file line-ending flips (AGENT_RULES §24, §32, §34).

Some write paths on Windows (PowerShell Set-Content/Out-File, some editor writes) turn a whole LF
file into CRLF. The pre-commit hook blocks that commit; this finds the files and puts each one back
to the line-ending style it has at HEAD, keeping your real edits.

Usage (repo root):
  py -3 tools\\guard\\eol.py                 # list modified tracked files whose EOL style differs from HEAD
  py -3 tools\\guard\\eol.py --fix <path>    # convert that file back to HEAD's style (LF or CRLF)
  py -3 tools\\guard\\eol.py --fix-all       # every listed file
  py -3 tools\\guard\\eol.py --selftest
Files that are mixed at HEAD are reported, never auto-fixed (edit only the intended lines, §24).
"""
import argparse
import os
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import guardlib as G  # noqa: E402


def style(data):
    crlf = data.count(b"\r\n")
    lf = data.count(b"\n")
    if lf == 0:
        return "none"
    if crlf == 0:
        return "LF"
    if crlf == lf:
        return "CRLF"
    return "mixed"


def head_bytes(path):
    r = subprocess.run(["git", "-C", G.ROOT, "show", "HEAD:" + path], capture_output=True)
    return r.stdout if r.returncode == 0 else None


def flips():
    out = []
    r = G.git("diff", "--name-only", "HEAD")
    for p in [x.strip() for x in r.stdout.splitlines() if x.strip()]:
        fp = os.path.join(G.ROOT, p)
        if not os.path.isfile(fp):
            continue
        hb = head_bytes(p)
        if hb is None:
            continue
        with open(fp, "rb") as f:
            wb = f.read()
        hs, ws = style(hb), style(wb)
        if hs != ws and hs != "none" and ws != "none":
            out.append((p, hs, ws))
    return out


def fix(path, target):
    fp = os.path.join(G.ROOT, path)
    with open(fp, "rb") as f:
        data = f.read()
    norm = data.replace(b"\r\n", b"\n")
    if target == "CRLF":
        norm = norm.replace(b"\n", b"\r\n")
    with open(fp, "wb") as f:
        f.write(norm)


def main(argv=None):
    G.force_utf8_stdout()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--fix")
    ap.add_argument("--fix-all", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args(argv)
    if a.selftest:
        return selftest()
    found = flips()
    if a.fix or a.fix_all:
        targets = [f for f in found if a.fix_all or f[0].replace("\\", "/") == a.fix.replace("\\", "/")]
        if not targets:
            print("EOL nothing to fix%s" % ((" for " + a.fix) if a.fix else ""))
            return 0
        for p, hs, ws in targets:
            if hs == "mixed":
                print("EOL SKIP %s (mixed at HEAD - restore only your lines by hand)" % p)
                continue
            fix(p, hs)
            print("EOL FIXED %s %s -> %s" % (p, ws, hs))
        r = G.git("diff", "--stat", "--", *[t[0] for t in targets])
        print(r.stdout.rstrip() or "(no diff left)")
        return 0
    if not found:
        print("EOL OK: no whole-file line-ending flips against HEAD")
        return 0
    for p, hs, ws in found:
        print("EOL FLIP %s HEAD=%s now=%s  -> py -3 tools\\guard\\eol.py --fix %s" % (p, hs, ws, p))
    return 1


def selftest():
    tmp = tempfile.mkdtemp(prefix="guard_eol_")
    old = G.ROOT
    ok = True
    try:
        G.ROOT = tmp
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
        run = lambda *a: subprocess.run(["git", "-C", tmp] + list(a), check=True, capture_output=True, env=env)  # noqa: E731
        run("init", "-q")
        run("config", "core.autocrlf", "false")
        open(os.path.join(tmp, "a.md"), "wb").write(b"one\ntwo\n")
        open(os.path.join(tmp, "b.md"), "wb").write(b"x\n")
        run("add", "-A")
        run("commit", "-q", "-m", "init")
        open(os.path.join(tmp, "a.md"), "wb").write(b"one\r\ntwo\r\nthree\r\n")
        f = flips()
        c1 = f == [("a.md", "LF", "CRLF")]
        main(["--fix", "a.md"])
        c2 = open(os.path.join(tmp, "a.md"), "rb").read() == b"one\ntwo\nthree\n"
        c3 = flips() == []
        for name, good in (("flip detected", c1), ("fixed keeps the edit", c2), ("clean after fix", c3)):
            print("SELFTEST %s %s" % ("PASS" if good else "FAIL", name))
            ok = ok and good
    finally:
        G.ROOT = old
        shutil.rmtree(tmp, ignore_errors=True)
    print("SELFTEST eol %s" % ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
