#!/usr/bin/env python3
"""known_bad.py - every checker must still refuse a sample that is known to be bad (AGENT_RULES §32).

A checker that lets everything pass looks exactly like a clean repo. This runs the self-test of each
Python checker, and stages one bad sample after the other for the commit hook in a scratch repo:
each must be blocked, and a good one must not be.

  python tools/guard/known_bad.py          # KNOWN_BAD <n>/<n> PASS, exit 0; FAIL = a checker is blind, exit 1

The commit hook runs it when a commit changes a file of CHECKERS. The checkers written in Luau have their
known-bad samples in tests/lune/specs (UiLayoutCheck, VisDiff) and tests/lune/negative.
Stdlib only, Python 3.11+. Works on Windows and Linux.
"""
import os
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import guardlib as G  # noqa: E402

# a commit that changes one of these runs this file (tools/hooks/precommit_check.py)
CHECKERS = ("tools/guard/", "tools/hooks/", "tools/coord/", "tools/hash_fnv.py", "tools/game_config.py")
SELFTESTS = ("tools/guard/done_check.py", "tools/guard/eol.py", "tools/guard/checkpoint.py", "tools/guard/run.py",
             "tools/guard/plan_new.py", "tools/coord/lock.py", "tools/hooks/precommit_check.py", "tools/hash_fnv.py")

LINES = "".join("line %d\n" % n for n in range(30))
# (name, path, bytes, part of the hook's message; "" = it must not be blocked)
SAMPLES = (
    ("a good file", "docs/note.md", b"one line\n", ""),
    ("a private key", "docs/note.md", ("-----BEGIN " + "PRIVATE KEY-----\n").encode(), "private key"),
    ("an API key", "tools/x.txt", ("api_key = \"" + "a1B2" * 8 + "\"\n").encode(), "API key"),
    ("a scratch log", "out.log", b"x\n", "root log file"),
    ("a place file", "assets/a.rbxl", b"x", "place file"),
    ("flipped line endings", "docs/long.md", LINES.replace("\n", "\r\n").encode(), "line endings flipped"),
    ("CR in Luau", "tests/a.lua", b"return 1\r\n", "CR characters"),
    ("broken JSON", "docs/a.json", b"{\"a\": }\n", "invalid JSON"),
    ("broken Python", "tools/a.py", b"def f(:\n", "does not compile"),
)


def say(name, ok, why=""):
    print("KNOWN_BAD %s: %s%s" % (name, "ok" if ok else "MISSED", " (" + why + ")" if why and not ok else ""))
    return ok


def hook_samples(root):
    """The commit hook on each sample, in a scratch repo that holds this checkout's tools."""
    # the commit that started this left its own index and folder in the environment
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}

    def git(*args):
        subprocess.run(["git", "-c", "core.autocrlf=false", "-c", "core.hooksPath=", "-c", "user.name=known-bad",
                        "-c", "user.email=known-bad@localhost", *args], cwd=root, env=env, check=True, capture_output=True)
    skip = shutil.ignore_patterns("__pycache__")
    for d in ("tools/hooks", "tools/guard"):
        shutil.copytree(os.path.join(G.ROOT, d), os.path.join(root, d), ignore=skip)
    for f in ("tools/game_config.py", "game.toml", "stylua.toml", "selene.toml"):
        if os.path.isfile(os.path.join(G.ROOT, f)):
            shutil.copy(os.path.join(G.ROOT, f), os.path.join(root, f))
    os.makedirs(os.path.join(root, "docs"), exist_ok=True)
    with open(os.path.join(root, "docs", "long.md"), "wb") as fh:
        fh.write(LINES.encode())
    git("init", "-q")
    git("add", "-A")
    git("commit", "-q", "-m", "start")
    out = []
    for name, path, data, want in SAMPLES:
        full = os.path.join(root, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as fh:
            fh.write(data)
        git("add", "-f", "--", path)
        r = subprocess.run([sys.executable, "tools/hooks/precommit_check.py", "pre-commit"], cwd=root, env=env,
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
        ok = r.returncode == 0 if not want else r.returncode == 1 and want in r.stdout
        out.append(say("hook, " + name, ok, (r.stdout + r.stderr).strip()[-300:]))
        git("reset", "-q", "--hard")
        git("clean", "-qfd")
    return out


def main():
    G.force_utf8_stdout()
    out = []
    for rel in SELFTESTS:
        r = subprocess.run([sys.executable, os.path.join(G.ROOT, rel), "--selftest"], cwd=G.ROOT, capture_output=True,
                           text=True, encoding="utf-8", errors="replace",
                           env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")})
        out.append(say(rel, r.returncode == 0, (r.stdout + r.stderr).strip()[-300:]))
    root = tempfile.mkdtemp(prefix="known_bad_")
    try:
        out += hook_samples(root)
    finally:
        shutil.rmtree(root, ignore_errors=True)
    print("KNOWN_BAD %d/%d %s" % (sum(out), len(out), "PASS" if all(out) else "FAIL"))
    return 0 if all(out) else 1


if __name__ == "__main__":
    raise SystemExit(main())
