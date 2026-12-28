#!/usr/bin/env python
"""hash_fnv.py — Python twin of tools/hash_fnv.ps1 (FNV-1a 32 of git blobs). Same output lines.

Use either; the gate may run both and require identical maps as a cross-check of the PowerShell arithmetic.

  python tools/hash_fnv.py --selftest
  python tools/hash_fnv.py --all [--rev HEAD] [--json out.json]
  python tools/hash_fnv.py src/server/Services/SampleService.lua tests/checks/SampleService_check.lua
"""
import argparse
import json
import os
import subprocess
import sys

REPO = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))


def fnv1a32(data: bytes) -> str:
    h = 0x811C9DC5
    for b in data:
        h ^= b
        h = (h * 0x01000193) & 0xFFFFFFFF
    return f"{h:08x}"


def git(repo, *args) -> bytes:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True).stdout


def read_blobs(repo, rev, rels):
    """All blobs through ONE `git cat-file --batch` process (one git call per file
    took ~40 s for --all; one batch takes ~1 s). Yields (rel, bytes | None, error)."""
    spec = "".join(f"{rev}:{r}\n" for r in rels).encode("utf-8")
    p = subprocess.run(["git", "cat-file", "--batch"], cwd=repo, input=spec, capture_output=True)
    if p.returncode != 0:
        raise RuntimeError("git cat-file --batch failed: " + p.stderr.decode(errors="replace").strip())
    buf, pos = p.stdout, 0
    for rel in rels:
        nl = buf.index(b"\n", pos)
        header = buf[pos:nl].decode("utf-8", errors="replace")
        pos = nl + 1
        parts = header.split(" ")
        if len(parts) == 3 and parts[2].isdigit():
            size = int(parts[2])
            data = buf[pos:pos + size]
            pos += size + 1  # the blob is followed by one LF
            if parts[1] != "blob":
                yield rel, None, f"not a blob ({parts[1]})"
            else:
                yield rel, data, None
        else:
            yield rel, None, header


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("paths", nargs="*")
    ap.add_argument("--rev", default="HEAD")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--json")
    ap.add_argument("--repo", default=REPO)
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        ok = True
        for s, want in (("", "811c9dc5"), ("a", "e40c292c"), ("foobar", "bf9cf968")):
            got = fnv1a32(s.encode())
            ok &= got == want
            print(f"{'PASS' if got == want else 'FAIL'}: fnv1a32('{s}') = {got} expect {want}")
        print("INFO: fnv1a32('local x = 1\\n') =", fnv1a32(b"local x = 1\n"))
        print("INFO: fnv1a32('Roblox game') =", fnv1a32(b"Roblox game"))
        print("INFO: fnv1a32(U+00E9 as UTF-8 C3 A9) =", fnv1a32("é".encode()))
        print(f"HASH_FNV SELFTEST {'PASS' if ok else 'FAIL'}")
        return 0 if ok else 1
    paths = a.paths
    if a.all:
        listed = git(a.repo, "ls-tree", "-r", "--name-only", a.rev, "--", "src", "tests").decode()
        paths = sorted(p for p in listed.split("\n") if p.endswith((".lua", ".luau")))
    if not paths:
        ap.error("give paths, --all or --selftest")
    sha = git(a.repo, "rev-parse", a.rev).decode().strip()
    out, fail = {}, 0
    rels = []
    for p in paths:  # `a,b,c` (as the .ps1's -Paths takes them) works here too
        rels += [x.strip().replace("\\", "/") for x in p.split(",") if x.strip()]
    for rel, data, err in read_blobs(a.repo, a.rev, rels):
        if data is None:
            fail += 1
            print(f"ERROR {rel} {err}")
            continue
        out[rel] = fnv1a32(data)
        print(f"REV {rel} {out[rel]} ({len(data)} bytes)")
    if a.json:
        with open(a.json, "w", encoding="utf-8", newline="\n") as fh:
            json.dump({"rev": sha, "files": out}, fh, indent=1)
            fh.write("\n")
    print(f"HASH_FNV {len(out)} files at {sha[:7]} {'PASS' if not fail else f'FAIL ({fail} errors)'}")
    return 0 if not fail else 1


if __name__ == "__main__":
    sys.exit(main())
