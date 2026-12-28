#!/usr/bin/env python
"""precommit_check.py — the repo's commit guard (called by tools/hooks/pre-commit and commit-msg).

Install once (repo root):
    git config core.hooksPath tools/hooks
Every check below enforces a rule that already exists in AGENT_RULES.md; the hook just makes the
computer catch it at commit time instead of the coordinator at review time.

pre-commit stage (python tools/hooks/precommit_check.py pre-commit)
  BLOCK  scratch / generated files staged (root *.log, .s<NN>_* scratch, tmp/, *.rbxl*, gen/ raw
         generations, __pycache__, .hk_* lists, sourcemap.json)            AGENT_RULES §9 commit rule
  BLOCK  a staged blob > 25 MB (warn > 5 MB)                                 repo hygiene
  BLOCK  likely secrets in added lines (.ROBLOSECURITY, API keys, private keys)   credentials rule
  BLOCK  whole-file line-ending flip on a MODIFIED file (LF<->CRLF over > 50 % of lines)  §24 mixed-EOL rule
  BLOCK  CR characters in staged src/**/*.lua(u) or tests/**/*.lua(u) (stylua line_endings = Unix)
  BLOCK  stylua --check fails on staged .lua/.luau under src/ or tests/       stylua.toml style
  BLOCK  selene errors on staged .lua/.luau under src/ (warnings are printed, not blocking)
  BLOCK  staged .py does not compile; staged .json does not parse
  BLOCK  docs/design/ASSET_LEDGER.md staged and `ledger.py check` fails (asset pipeline only)
  BLOCK  a checker changed (tools/guard, hooks, coord, hash_fnv.py) and tools/guard/known_bad.py finds one
         that no longer refuses its known-bad sample                          AGENT_RULES §32
  WARN   stylua / selene not installed (run `rokit install`) — reported, not blocking
commit-msg stage (python tools/hooks/precommit_check.py commit-msg <msgfile>)
  BLOCK  message starts with "<SPRINT-ID>:" and docs/progress/<ID>_PLAN.md has a
         "Files this sprint may change" section, but a staged path matches none of its entries
         (always allowed: docs/progress/<ID>_*, docs/progress/STATE.md, docs/progress/state/*, docs/evidence/<ID>/**,
          docs/memory/** — project memory, committed by the coordinator from MEMORY_NOTE lines)
Overrides (only when the owner or the coordinator approved it in the kickoff, and say so in the commit
body). <PREFIX> is game.toml's [game] env_prefix; GAME_ALLOW_* is read too:
    <PREFIX>_ALLOW_EOL="path1;path2"   approved renormalize      <PREFIX>_ALLOW_BIG="path"   approved large file
    <PREFIX>_ALLOW_SCOPE="path"        approved extra file outside the plan list
Never use `git commit --no-verify` (AGENT_RULES §32).
Self-test (no git needed): python tools/hooks/precommit_check.py --selftest
"""
import fnmatch
import json
import os
import py_compile
import re
import shutil
import subprocess
import sys
import tempfile

# code the Studio import took from the owner's place (Roblox game factory plan 11 R2): format,
# lint and line endings are reported, never blocking (it is the owner's code as Studio holds
# it; blocking it would keep the import, and every hand edit accepted later, from landing)
STUDIO = "src/studio/"
# the landed import's hashes: without them a push cannot tell the owner's Studio edits apart
IMPORT_FILE = ".foundry/studio-import.json"

ROOT = None
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
try:
    import game_config  # tools/game_config.py: reads game.toml

    PFX = game_config.env_prefix()
except Exception:  # noqa: BLE001 - a missing or broken game.toml must not stop the guard
    game_config = None
    PFX = "GAME"
SCRATCH = [
    ("*.log", lambda p: "/" not in p, "root log file (rojo serve / scratch)"),
    (".s[0-9]*", lambda p: "/" not in p, "sprint scratch script at the repo root"),
    (".hk_*", lambda p: True, "coordinator scratch list"),
    ("tmp/*", lambda p: True, "tmp/ scratch"),
    ("tmp_*", lambda p: "/" not in p, "root-level tmp_* scratch (.gitignore covers git only; the hook must too)"),
    ("*.rbxl", lambda p: True, "place file"),
    ("*.rbxlx", lambda p: True, "place file"),
    ("*.rbxl.lock", lambda p: True, "Studio lock file"),
    ("*/__pycache__/*", lambda p: True, "Python cache"),
    ("*.pyc", lambda p: True, "Python cache"),
    ("sourcemap.json", lambda p: True, "generated sourcemap"),
    ("assets/source/*/gen/*", lambda p: True, "raw generations (gen/ is never committed)"),
    ("*.view.jpg", lambda p: True, "capture preview copy"),
]
SECRETS = [
    (re.compile(r"_\|WARNING:-DO-NOT-SHARE-THIS"), "Roblox .ROBLOSECURITY cookie"),
    (re.compile(r"\.ROBLOSECURITY\s*[=:]\s*\S{20,}"), "Roblox cookie assignment"),
    (re.compile(r"-----BEGIN (RSA |EC |OPENSSH |)PRIVATE KEY-----"), "private key"),
    (re.compile(r"(?i)(x-api-key|api[_-]?key|open[_-]?cloud[_-]?key|secret|token)\s*[=:]\s*['\"][A-Za-z0-9+/_\-]{24,}['\"]"), "API key/token literal"),
    (re.compile(r"AKIA[0-9A-Z]{16}"), "AWS access key"),
    (re.compile(r"sk-[A-Za-z0-9]{32,}"), "API secret key"),
]
# the same list as tools/guard/known_bad.py CHECKERS
CHECKERS = ("tools/guard/", "tools/hooks/", "tools/coord/", "tools/hash_fnv.py", "tools/game_config.py")
BIG_WARN, BIG_BLOCK = 5 * 1024 * 1024, 25 * 1024 * 1024


def git(*args, binary=False, check=True):
    p = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, check=False)
    if check and p.returncode != 0:
        raise SystemExit(f"git {' '.join(args)} failed: {p.stderr.decode(errors='replace').strip()}")
    return p.stdout if binary else p.stdout.decode("utf-8", errors="replace")


def staged():
    """[(status, path)] for added/copied/modified/renamed files in the index."""
    out = []
    for line in git("diff", "--cached", "--name-status", "--diff-filter=ACMR", "-z").split("\0"):
        if not line:
            continue
        out.append(line)
    rows, i = [], 0
    while i < len(out):
        st = out[i]
        if st.startswith(("R", "C")):
            rows.append((st[0], out[i + 2]))
            i += 3
        else:
            rows.append((st[0], out[i + 1]))
            i += 2
    return rows


def blob(rev_path):
    return git("show", rev_path, binary=True, check=False)


def env_list(name):
    """name = "ALLOW_EOL" etc.: the ';' list in <PREFIX>_<name>, else GAME_<name>."""
    raw = ""
    for n in (f"{PFX}_{name}", f"GAME_{name}"):
        if os.environ.get(n):
            raw = os.environ[n]
            break
    return [p.strip().replace("\\", "/") for p in raw.split(";") if p.strip()]


def eol_style(data):
    crlf = data.count(b"\r\n")
    lf = data.count(b"\n") - crlf
    return crlf, lf


def find_tool(name):
    t = shutil.which(name)
    if t:
        return t
    home = os.path.expanduser("~")
    for c in (os.path.join(home, ".rokit", "bin", name), os.path.join(home, ".rokit", "bin", name + ".exe"),
              os.path.join(home, ".cargo", "bin", name)):
        if os.path.exists(c):
            return c
    return None


def pre_commit():
    problems, warnings = [], []
    rows = staged()
    paths = [p for _, p in rows]
    allow_eol, allow_big = env_list("ALLOW_EOL"), env_list("ALLOW_BIG")
    gone = git("diff", "--cached", "--name-only", "--diff-filter=D", "--no-renames", "-z",
               check=False)
    if IMPORT_FILE in gone.split("\0"):
        problems.append(f"{IMPORT_FILE}: the Studio import's hashes; deleting or moving it stops "
                        "every Studio push (Foundry could no longer tell the owner's Studio "
                        "edits apart). Keep it")

    for st, p in rows:
        for pat, extra, why in SCRATCH:
            if (fnmatch.fnmatch(p, pat) or fnmatch.fnmatch("/" + p, "*/" + pat)) and extra(p):
                problems.append(f"{p}: {why} — unstage it (git restore --staged {p})")
                break

    lua_src, lua_any, pys, jsons = [], [], [], []
    tmpdir = tempfile.mkdtemp(prefix="game_hook_")
    for st, p in rows:
        data = blob(":" + p)
        size = len(data)
        if size > BIG_BLOCK and p not in allow_big:
            problems.append(f"{p}: {size / 1048576:.1f} MB staged (limit 25 MB; {PFX}_ALLOW_BIG only with approval)")
        elif size > BIG_WARN:
            warnings.append(f"{p}: {size / 1048576:.1f} MB — is this a delivery file that belongs in git?")
        if b"\0" in data[:8000]:
            continue  # binary
        # secrets: only lines this commit ADDS
        added = git("diff", "--cached", "-U0", "--", p, check=False)
        for line in added.splitlines():
            if line.startswith("+") and not line.startswith("+++"):
                for rx, what in SECRETS:
                    if rx.search(line):
                        problems.append(f"{p}: looks like a {what} in an added line — never commit credentials")
                        break
        # whole-file EOL flip on modified files
        if st == "M" and p not in allow_eol:
            head = blob("HEAD:" + p)
            hc, hl = eol_style(head)
            sc, sl = eol_style(data)
            total = max(1, hc + hl)
            if (hc > hl and sl > sc and abs(sl - hl) > 0.5 * total) or (hl > hc and sc > sl and abs(sc - hc) > 0.5 * total):
                problems.append(f"{p}: line endings flipped for the whole file (HEAD crlf={hc} lf={hl} -> staged crlf={sc} lf={sl}); "
                                "edit only the intended lines (AGENT_RULES §24). Approved renormalize: " + PFX + "_ALLOW_EOL")
        if p.endswith((".lua", ".luau")) and p.startswith(STUDIO):
            # the owner's code as Studio holds it: never formatted or linted here (an import of
            # thousands of scripts would also run past the commit's time limit)
            if b"\r" in data:
                warnings.append(f"{p}: CR characters in Luau source (from Studio; not blocking)")
        elif p.endswith((".lua", ".luau")) and p.startswith(("src/", "tests/")):
            if b"\r" in data:
                problems.append(f"{p}: CR characters in Luau source (stylua line_endings = Unix)")
            local = os.path.join(tmpdir, p.replace("/", "__"))
            with open(local, "wb") as fh:
                fh.write(data)
            lua_any.append((p, local))
            if p.startswith("src/"):
                lua_src.append((p, local))
        elif p.endswith(".py"):
            local = os.path.join(tmpdir, p.replace("/", "__"))
            with open(local, "wb") as fh:
                fh.write(data)
            pys.append((p, local))
        elif p.endswith(".json"):
            jsons.append((p, data))

    stylua = find_tool("stylua")
    if lua_any:
        if not stylua:
            warnings.append("stylua not found — run `rokit install`; formatting NOT checked")
        else:
            cfg = os.path.join(ROOT, "stylua.toml")
            for p, local in lua_any:
                r = subprocess.run([stylua, "--check", "-f", cfg, local], capture_output=True, text=True)
                if r.returncode != 0:
                    problems.append(f"{p}: stylua --check fails — run `stylua {p}` and re-stage")
    selene = find_tool("selene")
    if lua_src:
        if not selene:
            warnings.append("selene not found — run `rokit install`; lint NOT checked")
        else:
            for p, local in lua_src:
                r = subprocess.run([selene, "--display-style", "quiet", local], cwd=ROOT, capture_output=True, text=True)
                out = (r.stdout + r.stderr).replace(local, p)
                # selene ends with a "Results:" block: "<n> errors", "<n> warnings", "<n> parse errors"
                def count(label):
                    m = re.search(rf"^(\d+) {label}$", out, re.M)
                    return int(m.group(1)) if m else 0
                if "Results:" not in out:
                    # selene itself could not run (missing roblox std, bad selene.toml): say so, never block on it
                    warnings.append(f"{p}: selene did not run ({out.strip().splitlines()[0] if out.strip() else 'no output'}) — lint NOT checked; fix selene (rokit install / selene generate-roblox-std)")
                    continue
                n_err, n_warn, n_parse = count("errors"), count("warnings"), count("parse errors")
                detail = [l for l in out.strip().splitlines() if l.strip() and not re.match(r"^(Results:|\d+ (errors|warnings|parse errors))$", l.strip())]
                if n_err or n_parse or (r.returncode != 0 and not (n_warn and not n_err)):
                    problems.append(f"{p}: selene {n_err} error(s), {n_parse} parse error(s):\n      " + "\n      ".join(detail[:8]))
                elif n_warn:
                    warnings.append(f"{p}: selene {n_warn} warning(s) (not blocking):\n      " + "\n      ".join(detail[:5]))
    for p, local in pys:
        try:
            py_compile.compile(local, doraise=True)
        except py_compile.PyCompileError as e:
            problems.append(f"{p}: Python does not compile: {str(e).splitlines()[-1]}")
    for p, data in jsons:
        try:
            json.loads(data.decode("utf-8-sig"))
        except Exception as e:  # noqa: BLE001
            problems.append(f"{p}: invalid JSON ({e})")
    if "docs/design/ASSET_LEDGER.md" in paths:
        tool = os.path.join(ROOT, "tools", "assets", "ledger.py")
        if os.path.exists(tool):
            led = os.path.join(tmpdir, "ledger.md")
            with open(led, "wb") as fh:
                fh.write(blob(":docs/design/ASSET_LEDGER.md"))
            r = subprocess.run([sys.executable, tool, "check", "--file", led], capture_output=True, text=True)
            if r.returncode != 0:
                problems.append("docs/design/ASSET_LEDGER.md: ledger.py check fails:\n      " + "\n      ".join(r.stdout.strip().splitlines()[-6:]))
    known = os.path.join(ROOT, "tools", "guard", "known_bad.py")
    gone = git("diff", "--cached", "--name-only", "--diff-filter=D", "-z").split("\0")
    if os.path.exists(known) and any(p.endswith(".py") and p.startswith(CHECKERS) for p in [*paths, *gone]):
        r = subprocess.run([sys.executable, known], cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
                           errors="replace")
        if r.returncode != 0:
            missed = [ln for ln in (r.stdout + r.stderr).splitlines() if "MISSED" in ln or "Error" in ln]
            problems.append("tools/guard/known_bad.py: a checker lets a known-bad sample pass:\n      "
                            + "\n      ".join(missed[:8] or ["it did not finish"]))
    shutil.rmtree(tmpdir, ignore_errors=True)
    return report("pre-commit", paths, problems, warnings)


def plan_entries(sprint):
    path = os.path.join(ROOT, "docs", "progress", f"{sprint}_PLAN.md")
    if not os.path.exists(path):
        return None
    entries, on = [], False
    for line in open(path, encoding="utf-8", errors="replace"):
        s = line.strip()
        if re.match(r"^#{2,4}\s+Files this sprint may change", s, re.I):
            on = True
            continue
        if on and s.startswith("#"):
            break
        if on:
            m = re.match(r"^[-*]\s+((?:`[^`]+`\s*(?:,|\+|&|and)?\s*)+)", s)
            if m:
                # a bullet may list several paths ("`a`, `b`, `c` (why)");
                # every path in the bullet's LEADING run counts (later backticks are prose)
                for p in re.findall(r"`([^`]+)`", m.group(1)):
                    entries.append(p.strip())
    return entries


def commit_msg(msg_file):
    msg = open(msg_file, encoding="utf-8", errors="replace").read()
    first = msg.strip().splitlines()[0] if msg.strip() else ""
    m = re.match(r"^([A-Z]{1,4}[0-9A-Za-z.\-]*[0-9][0-9A-Za-z.\-]*):", first)
    rows = staged()
    paths = [p for _, p in rows]
    if not m:
        print(f"commit-msg: no sprint prefix in '{first[:60]}' — scope check skipped (housekeeping commit)")
        return 0
    sprint = m.group(1)
    entries = plan_entries(sprint)
    if entries is None:
        print(f"commit-msg: docs/progress/{sprint}_PLAN.md not found — scope check skipped")
        return 0
    if not entries:
        print(f"commit-msg: {sprint}_PLAN.md has no 'Files this sprint may change' list — scope check skipped (add one)")
        return 0
    problems = scope_problems(sprint, entries, paths, env_list("ALLOW_SCOPE"))
    return report(f"commit-msg ({sprint})", paths, problems, [])


def always_allowed(sprint):
    """Paths every '<ID>:' commit may stage whatever the plan lists (closeout files, project memory)."""
    return [f"docs/progress/{sprint}_*", "docs/progress/STATE.md", "docs/progress/state/*", f"docs/evidence/{sprint}/*",
            "docs/memory/*"]


def scope_problems(sprint, entries, paths, allowed_extra=()):
    problems = []
    for p in paths:
        if p in allowed_extra:
            continue
        if not any(fnmatch.fnmatch(p, e) or p == e or p.startswith(e.rstrip("/") + "/")
                   for e in entries + always_allowed(sprint)):
            problems.append(f"{p}: not in {sprint}_PLAN.md 'Files this sprint may change' — unstage it, or file a "
                            f"SCOPE_REQUEST ({PFX}_ALLOW_SCOPE only for a one-off approved file)")
    return problems


def selftest():
    entries = ["src/Foo.lua", "tests/T_1_check.lua", "assets/source/ui/"]
    cases = [
        ("src/Foo.lua", True), ("assets/source/ui/a/b.png", True),
        ("docs/progress/T-1_SUMMARY.md", True), ("docs/evidence/T-1/shot.png", True),
        ("docs/memory/DECISIONS.md", True), ("docs/memory/sprints/T-1.md", True),
        ("docs/progress/T-2_SUMMARY.md", False), ("src/Bar.lua", False), ("docs/memoryx.md", False),
    ]
    ok = True
    for path, allowed in cases:
        got = not scope_problems("T-1", entries, [path])
        good = got == allowed
        ok = ok and good
        print(f"SELFTEST {'PASS' if good else 'FAIL'} scope {path}: {'allowed' if got else 'blocked'}")
    good = not scope_problems("T-1", entries, ["src/Bar.lua"], ["src/Bar.lua"])
    ok = ok and good
    print(f"SELFTEST {'PASS' if good else 'FAIL'} scope {PFX}_ALLOW_SCOPE override")
    print(f"SELFTEST precommit_check {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


def report(stage, paths, problems, warnings):
    print(f"[{stage}] {len(paths)} staged file(s)")
    for w in warnings:
        print("  WARN:", w)
    for p in problems:
        print("  BLOCK:", p)
    if problems:
        print(f"[{stage}] COMMIT BLOCKED ({len(problems)} problem(s)). Fix them; never use --no-verify.")
        return 1
    print(f"[{stage}] OK")
    return 0


def main():
    global ROOT
    if sys.argv[1:2] == ["--selftest"]:
        return selftest()
    ROOT = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True).stdout.strip()
    if not ROOT:
        print("not inside a git repository")
        return 1
    stage = sys.argv[1] if len(sys.argv) > 1 else "pre-commit"
    if stage == "pre-commit":
        return pre_commit()
    if stage == "commit-msg":
        return commit_msg(sys.argv[2])
    print("usage: precommit_check.py pre-commit | commit-msg <file>")
    return 2


if __name__ == "__main__":
    sys.exit(main())
