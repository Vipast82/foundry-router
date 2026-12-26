"""python -m foundry_selfbuild <guarded|relcheck|count> ... : read-only; see the package's docstring.

Exit code: 0 = the command ran (for relcheck: and every check holds), 1 = relcheck found a
check that does not hold, 2 = the command could not run (a bad argument, no such commit, a
fault of this program).

Run it from a checkout you trust (the last release) and point `--repo` at the version to look
at. `python -m` loads this package, and Python's own modules, from the folder it is run in: run
inside the checkout under check, it is that version's copy that does the checking.
"""
from __future__ import annotations

import argparse
import json
import sys

from . import count, git, protected, relcheck


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="python -m foundry_selfbuild", description=(
        "Read-only release checks for the Foundry repository. Nothing is written, fetched, "
        "tagged or pushed."))
    p.add_argument("--repo", default=".", help="the git repository to read (default: this folder)")
    p.add_argument("--json", action="store_true", help="print the report as JSON")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name, text in (("guarded", "which guarded files differ between two commits"),
                       ("relcheck", "the checks before a release is pushed")):
        c = sub.add_parser(name, help=text)
        c.add_argument("base", help="the release before (a tag or commit)")
        c.add_argument("head", help="the new version (a tag or commit)")
    c = sub.add_parser("count", help="how often past releases touched a guarded file")
    c.add_argument("--last", type=int, default=50, help="how many releases back (default 50)")
    a = p.parse_args(argv)
    try:
        if a.cmd == "guarded":
            rep, say, code = protected.report(a.repo, a.base, a.head), protected.text, 0
        elif a.cmd == "relcheck":
            rep, say = relcheck.check(a.repo, a.base, a.head), relcheck.text
            code = 0 if rep["ok"] else 1
        else:
            if not 1 <= a.last <= 500:
                raise git.GitError("--last is a number from 1 to 500")
            rep, say, code = count.over(a.repo, a.last), count.text, 0
    except git.GitError as e:
        print(f"foundry_selfbuild: {e}", file=sys.stderr)
        return 2
    except Exception as e:                                        # noqa: BLE001
        # exit code 1 means "a check does not hold": a fault of this program is never that
        print(f"foundry_selfbuild: could not finish ({type(e).__name__}: {e})"[:400], file=sys.stderr)
        return 2
    out = json.dumps(rep, indent=2, sort_keys=True) if a.json else say(rep)
    if hasattr(sys.stdout, "reconfigure"):
        # a title may hold a character the console's own code page lacks: written as \uXXXX
        sys.stdout.reconfigure(errors="backslashreplace")
    sys.stdout.write(out + "\n")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
