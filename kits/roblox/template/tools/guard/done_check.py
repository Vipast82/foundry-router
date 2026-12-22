#!/usr/bin/env python3
"""done_check.py - is this sprint really done? (AGENT_RULES §34, PB9)

Mechanical closeout checks that a narrated report cannot fake. Run it before the final report;
paste its output verbatim. Any FAIL = the status is NOT DONE (AGENT_RULES §9), fix the listed items.

Usage (repo root):
  py -3 tools\\guard\\done_check.py UI-1                 # tier read from the plan (default A)
  py -3 tools\\guard\\done_check.py ASSET-1 --tier C
  py -3 tools\\guard\\done_check.py FIX-1 --skip-rows GATE,BOOT,EVIDENCE   # track / fast-lane sprints
  py -3 tools\\guard\\done_check.py --selftest

Checks (tier A/B unless noted):
  PLAN      docs/progress/<ID>_PLAN.md exists, has "Files this sprint may change", no unticked "- [ ]" steps
  COMMITS   at least one commit whose message starts "<ID>:"
  CLEAN     no uncommitted change in any file the plan lists (AGENT_RULES §13)            (all tiers)
            (not counted, shown as a NOTE: docs/progress/<ID>_* closeout docs and docs/memory/**)
  SCOPE     every file changed by the sprint's commits is in the plan list or closeout-exempt (all tiers;
            docs/memory/** is always allowed: the coordinator commits project memory there)
  TEST      tests/checks/<ID>_check.lua (new) or tests/<ID>_check.lua exists, has a negative control (A/B)
  GATE      evidence log has "GATE <ID> PASS" as its LAST gate verdict, plus boot lines   (A/B)
  EVIDENCE  docs/progress/<ID>_EVIDENCE_RAW.log exists and is non-empty        (all tiers)
  SUMMARY   docs/progress/<ID>_SUMMARY.md exists; Status uses an AGENT_RULES §9 status word; every backticked repo path
            exists at HEAD; every API line in "Public API added" exists in committed source (summary drift)
  STATE     STATE.md has a ledger row for <ID>, <= 600 chars (SESSION_CORE §12)
--phase build  a BUILD session's check: open plan steps tagged (CLOSE) or about the closeout
            (summary, STATE row, closeout commit, MEMORY_NOTE, done_check itself) are a NOTE, not a FAIL, and
            the CLOSE-only rows (SUMMARY, PATHS, API, STATE) are SKIP. BUILD never writes the summary.
            Last line: DONE-CHECK <ID> BUILD PASS.
--skip-rows R1,R2  reports those rows as SKIP, never FAIL. Track and fast-lane sprints pass
            GATE,BOOT,EVIDENCE: the coordinator's merge gate / studio_gate supplies those rows.
Last line:  DONE-CHECK <ID> PASS   or   DONE-CHECK <ID> FAIL (<n> problems)
"""
import argparse
import fnmatch
import os
import re
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import guardlib as G  # noqa: E402

STATUS_OK = ["DONE", "NOT DONE", "COMPLETE-PENDING-VISUAL-REVIEW", "BLOCKED"]
ROBLOX_ROOTS = {"game", "workspace", "script", "Enum", "Instance", "Vector3", "Vector2", "CFrame", "UDim2", "UDim",
                "Color3", "TweenInfo", "task", "math", "string", "table", "os", "debug", "coroutine", "utf8", "bit32",
                "HttpService", "Players", "RunService", "ReplicatedStorage", "ServerScriptService", "ServerStorage",
                "StarterPlayer", "TweenService", "UserInputService", "DataStoreService", "MarketplaceService",
                "BadgeService", "CollectionService", "PathfindingService", "GuiService", "TextService", "Lighting",
                "SoundService", "ContextActionService", "MemoryStoreService", "GuiObject", "TextLabel", "TextButton",
                "Frame", "ScrollingFrame", "ImageLabel", "ImageButton", "ScreenGui", "Humanoid", "Model", "Part",
                "BasePart", "MeshPart", "Player", "RemoteEvent", "RemoteFunction", "BindableEvent", "Signal",
                "ModuleScript", "require", "print", "warn", "pcall", "typeof", "type", "ipairs", "pairs", "lune", "git",
                "py", "python", "pwsh", "selene", "stylua", "rojo"}
ALWAYS_SCOPE = ["docs/progress/{id}_*", "docs/progress/STATE.md", "docs/progress/state/*", "docs/evidence/{id}/*",
                "docs/progress/STATE_ARCHIVE.md", "docs/design/ASSET_LEDGER.md", "docs/memory/*"]
# CLEAN never counts these as dirty: the sprint's own closeout docs are written
# around the done_check run, and docs/memory is the coordinator's (it commits MEMORY_NOTEs).
CLEAN_IGNORE = ["docs/progress/{id}_*", "docs/memory/*"]
CLOSE_ROWS = ("SUMMARY", "PATHS", "API", "STATE")
# An open step a BUILD session must not loop on: tagged (CLOSE), or about the closeout records.
CLOSE_STEP = re.compile(r"\(CLOSE\)|^\s*[-*]\s+\[ \]\s*(?:\d+[.)]\s*)?(?:\*\*)?Close\b|closeout|done_check"
                        r"|_SUMMARY\.md|\bsummary\b|STATE(?:\.md)? row|MEMORY_NOTE", re.I)
ROWS = ("PLAN", "COMMITS", "CLEAN", "SCOPE", "EVIDENCE", "TEST", "GATE", "BOOT", "TIER-C", "SUMMARY", "PATHS",
        "API", "STATE")


class Report:
    def __init__(self, skip=()):
        self.rows = []
        self.fails = 0
        self.skip = set(skip or ())

    def add(self, status, check, text):
        if check in self.skip and status in ("PASS", "FAIL"):
            text, status = "%s [skipped; would be %s]" % (text, status), "SKIP"
        if status == "FAIL":
            self.fails += 1
        self.rows.append("%-4s %-8s %s" % (status, check, text))


def plan_files(plan_text):
    entries, on = [], False
    for line in plan_text.splitlines():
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


def plan_tier(plan_text):
    m = re.search(r"\*\*Tier:\*\*\s*([ABC])\b", plan_text) or re.search(r"\bTier[:\s]+\**([ABC])\b", plan_text)
    return m.group(1) if m else None


def in_scope(path, entries, sid):
    pats = entries + [p.format(id=sid) for p in ALWAYS_SCOPE]
    return any(fnmatch.fnmatch(path, e) or path == e or path.startswith(e.rstrip("/") + "/") for e in pats)


def sprint_commits(sid):
    # Not a "newest N commits" window: a track that merged master in can push its own commits out
    # of such a window, and the merge gate then reads "0 commit(s)" for a finished sprint. git
    # filters by subject over the whole history.
    r = G.git("log", "--format=%H %s", "-E", "--grep=^%s[: ]" % sid)
    out = []
    for line in r.stdout.splitlines():
        sha, _, subj = line.partition(" ")
        if subj.startswith(sid + ":") or subj.startswith(sid + " "):
            out.append((sha, subj))
    return out


def head_has_path(path):
    return G.git("cat-file", "-e", "HEAD:" + path).returncode == 0


def api_exists(owner, method):
    # function Owner:Method / function Owner.Method / Owner.Method = function / method = function (module tables)
    rx = re.compile(r"(function\s+[A-Za-z_][\w.]*[.:]%s\b|function\s+%s\b|\b%s\s*=\s*function\b|\[\"%s\"\]\s*=)"
                    % ((re.escape(method),) * 4))
    r = G.git("grep", "-n", "-F", method, "HEAD", "--", "src", "tests", "tools")
    return any(rx.search(line) for line in r.stdout.splitlines())


def is_close_step(line):
    return CLOSE_STEP.search(line) is not None


def check(sid, tier_arg, skip=(), phase="close"):
    skip = set(skip or ())
    if phase == "build":
        skip |= set(CLOSE_ROWS)
    rep = Report(skip)
    unknown = sorted(set(skip or ()) - set(ROWS))
    if unknown:
        rep.add("NOTE", "SKIP", "unknown row name(s) in --skip-rows: %s (known: %s)" % (", ".join(unknown), ",".join(ROWS)))
    fid = G.sprint_file_id(sid)
    prog = os.path.join(G.ROOT, "docs", "progress")
    plan_p = os.path.join(prog, sid + "_PLAN.md")

    # PLAN
    entries, tier = [], tier_arg
    if os.path.isfile(plan_p):
        pt = G.read_text(plan_p)
        entries = plan_files(pt)
        tier = tier_arg or plan_tier(pt) or "A"
        rep.add("PASS" if entries else "FAIL", "PLAN", "%s_PLAN.md: %d files listed%s" % (
            sid, len(entries), "" if entries else " - add a '### Files this sprint may change' list"))
        open_steps = [l.strip() for l in pt.splitlines() if re.match(r"^\s*[-*]\s+\[ \]", l)]
        if phase == "build":
            later = [l for l in open_steps if is_close_step(l)]
            open_steps = [l for l in open_steps if not is_close_step(l)]
            if later:
                rep.add("NOTE", "PLAN", "--phase build: %d CLOSE step(s) left for the CLOSE session: %s" % (
                    len(later), " | ".join(s[6:60] for s in later[:4])))
        if open_steps:
            rep.add("FAIL", "PLAN", "%d unticked step(s): %s" % (len(open_steps), " | ".join(s[6:70] for s in open_steps[:4])))
        stuck = re.findall(r"^#{2,4}\s+STUCK\b.*$", pt, re.M)
        if stuck:
            rep.add("NOTE", "PLAN", "%d STUCK note(s) in the plan - name them in the summary's Blocked / Issues" % len(stuck))
    else:
        tier = tier_arg or "A"
        rep.add("FAIL", "PLAN", "missing docs/progress/%s_PLAN.md (%s tools/guard/plan_new.py %s)" % (sid, G.PY, sid))
    rep.add("NOTE", "TIER", tier)

    # COMMITS
    commits = sprint_commits(sid)
    rep.add("PASS" if commits else "FAIL", "COMMITS", "%d commit(s) '%s: ...'%s" % (
        len(commits), sid, (" latest " + commits[0][0][:7]) if commits else ""))

    # Gather actual sprint ownership before checking cleanliness. Generic
    # closeout exemptions permit commits; they do not transfer unrelated WIP.
    touched = set()
    for sha, _ in commits:
        r = G.git("show", "--name-only", "--format=", sha)
        touched.update(x.strip() for x in r.stdout.splitlines() if x.strip())
    clean_entries = entries + sorted(touched) + [
        "docs/progress/%s_*" % sid, "docs/evidence/%s/*" % sid,
        "docs/progress/STATE.md", "docs/progress/STATE_ARCHIVE.md",
    ]

    # CLEAN (AGENT_RULES §13) for declared files, sprint artifacts and actual sprint writes.
    st = G.git("status", "--porcelain").stdout.splitlines()
    dirty, ignored = [], []
    ignore = [pat.format(id=sid) for pat in CLEAN_IGNORE]
    for line in st:
        p = line[3:].strip().strip('"')
        if " -> " in p:
            p = p.split(" -> ")[-1]
        if any(fnmatch.fnmatch(p, pat) for pat in ignore):
            ignored.append(line.strip())
            continue
        if p.endswith("/"):
            continue
        owned = any(fnmatch.fnmatch(p, e) or p == e or
                    p.startswith(e.rstrip("/") + "/") for e in clean_entries)
        if owned:
            dirty.append(line.strip())
    rep.add("PASS" if not dirty else "FAIL", "CLEAN", "uncommitted sprint files: %s" % (", ".join(dirty[:6]) if dirty else "none"))
    if ignored:
        rep.add("NOTE", "CLEAN", "not counted (closeout docs / docs/memory): %s" % ", ".join(ignored[:6]))

    # SCOPE: files touched by the sprint's commits
    out_scope = sorted(p for p in touched if entries and not in_scope(p, entries, sid))
    if commits and entries:
        rep.add("PASS" if not out_scope else "FAIL", "SCOPE", "%d files changed by %s commits%s" % (
            len(touched), sid, ("; outside the plan list: " + ", ".join(out_scope[:6])) if out_scope else ", all in the plan list"))

    # EVIDENCE
    ev_p = os.path.join(prog, sid + "_EVIDENCE_RAW.log")
    ev = G.read_text(ev_p) if os.path.isfile(ev_p) else ""
    rep.add("PASS" if ev.strip() else "FAIL", "EVIDENCE", "%s_EVIDENCE_RAW.log %s" % (sid, ("%d lines" % len(ev.splitlines())) if ev else "missing"))

    if tier in ("A", "B"):
        # TEST
        # a new check lives in the tests/checks/ folder mount; older ones in tests/
        trel = "tests/%s_check.lua" % fid
        if not os.path.isfile(os.path.join(G.ROOT, trel)) and os.path.isfile(
                os.path.join(G.ROOT, "tests", "checks", fid + "_check.lua")):
            trel = "tests/checks/%s_check.lua" % fid
        tp = os.path.join(G.ROOT, trel)
        if os.path.isfile(tp):
            tt = G.read_text(tp)
            neg = re.search(r"negative", tt, re.I) is not None
            rep.add("PASS" if neg else "FAIL", "TEST", "%s %s" % (trel, "has a negative control" if neg else "has NO negative control (§8)"))
            rep.add("PASS" if head_has_path(trel) else "FAIL", "TEST", "%s committed at HEAD" % trel)
        elif os.path.isfile(os.path.join(prog, sid + "_gate.json")) and head_has_path(
                "docs/progress/%s_gate.json" % sid):
            # fast-lane sprint (docs/rules/FAST_LANE_RULES.md "Keep", tests before commits): Lune specs + a Lune
            # negative control, listed in the plan and committed, stand in for the check file
            negs = [e for e in entries if e.startswith("tests/lune/negative/") and head_has_path(e)]
            specs = [e for e in entries if e.startswith("tests/lune/specs/") and head_has_path(e)]
            ok = bool(negs and specs)
            rep.add("PASS" if ok else "FAIL", "TEST", "fast lane: %d Lune spec(s), negative control %s (§8)"
                    % (len(specs), ", ".join(negs) if negs else "MISSING from the plan list"))
        else:
            rep.add("FAIL", "TEST", "missing tests/checks/%s_check.lua (or tests/%s_check.lua) (§8)" % (fid, fid))
        # GATE
        verdicts = re.findall(r"^GATE %s (PASS|FAIL)\b" % re.escape(sid), ev, re.M)
        if not verdicts:
            rep.add("FAIL", "GATE", "no 'GATE %s PASS|FAIL' line in the evidence log - close through tools\\gate.ps1 -Finish" % sid)
        else:
            rep.add("PASS" if verdicts[-1] == "PASS" else "FAIL", "GATE", "last gate verdict: GATE %s %s (%d gate run(s))" % (sid, verdicts[-1], len(verdicts)))
        boots = len(re.findall(r"Boot complete", ev))
        rep.add("PASS" if boots >= 2 else "FAIL", "BOOT", "%d 'Boot complete' line(s) in evidence (§21 needs server + client)" % boots)
    else:
        # a tier C plan may name an exact src/ or tests/ file (a comment
        # path fix); the plan's own list authorises it, never a glob
        listed = {e for e in (entries or []) if not any(ch in e for ch in "*?[")}
        nocode = [p for p in touched if (p.startswith("src/") or p.startswith("tests/"))
                  and p not in listed]
        rep.add("PASS" if not nocode else "FAIL", "TIER-C", "src/ tests/ changes in tier C commits: %s" % (", ".join(nocode[:5]) if nocode else "none"))

    # SUMMARY
    sp = os.path.join(prog, sid + "_SUMMARY.md")
    if not os.path.isfile(sp):
        rep.add("FAIL", "SUMMARY", "missing docs/progress/%s_SUMMARY.md" % sid)
    else:
        s = G.read_text(sp)
        m = re.search(r"^\*\*Status:\*\*\s*(.+)$", s, re.M)
        word = m.group(1).strip() if m else ""
        good = any(word.upper().startswith(w) for w in STATUS_OK)
        rep.add("PASS" if good else "FAIL", "SUMMARY", "Status '%s'%s" % (word[:60], "" if good else " - use DONE / NOT DONE / COMPLETE-PENDING-VISUAL-REVIEW / BLOCKED (AGENT_RULES §9)"))
        if re.search(r"\b(\d+)\s*/\s*\1\s+PASS\b", s) and "```" not in s:
            rep.add("FAIL", "SUMMARY", "states a PASS tally with no pasted output block (§13)")
        # backticked repo paths
        missing = []
        live = "\n".join(l for l in s.splitlines()
                         if not re.search(r"untracked|not committed|deleted|removed|scratch|superseded", l, re.I))
        for tok in set(re.findall(r"`([^`\s]+)`", live)):
            t = tok.strip().rstrip(".,;:")
            if "/" not in t or "<" in t or "*" in t or t.startswith("http") or "(" in t:
                continue
            if not re.search(r"\.(lua|luau|md|py|ps1|json|txt|log|png|webp|csv|toml|html|ogg|lua\.txt)$", t):
                continue
            if t.startswith("docs/progress/" + sid) or t.startswith("tmp/") or t.startswith("C:"):
                continue
            if not head_has_path(t) and not os.path.exists(os.path.join(G.ROOT, t)):
                missing.append(t)
        rep.add("PASS" if not missing else "FAIL", "PATHS", "summary paths missing at HEAD: %s" % (", ".join(sorted(missing)[:8]) if missing else "none"))
        # Public API lines
        api = re.search(r"^## Public API added\s*$(.*?)^## ", s, re.M | re.S)
        bad_api, n_api = [], 0
        if api:
            for line in api.group(1).splitlines():
                mm = re.match(r"^\s*`?([A-Za-z_][\w]*)(?:[.:]([A-Za-z_]\w*))+\s*\(", line)
                if not mm:
                    continue
                owner = mm.group(1)
                method = re.findall(r"[.:]([A-Za-z_]\w*)\s*\(", line)
                if owner in ROBLOX_ROOTS or not method:
                    continue
                n_api += 1
                if not api_exists(owner, method[0]):
                    bad_api.append("%s.%s" % (owner, method[0]))
        rep.add("PASS" if not bad_api else "FAIL", "API", "%d API line(s) checked against HEAD source%s" % (
            n_api, ("; NOT FOUND: " + ", ".join(bad_api[:8])) if bad_api else ""))

    # STATE row
    stp = os.path.join(prog, "STATE.md")
    if os.path.isfile(stp):
        rows = [l for l in G.read_text(stp).splitlines() if re.match(r"^\|\s*%s\s*\|" % re.escape(sid), l)]
        if not rows:
            rep.add("FAIL", "STATE", "no ledger row '| %s |' in STATE.md (§9, SESSION_CORE §12)" % sid)
        else:
            n = len(rows[-1])
            rep.add("PASS" if n <= 600 else "FAIL", "STATE", "ledger row %d chars (limit 600, SESSION_CORE §12)" % n)
    return rep


def main(argv=None):
    G.force_utf8_stdout()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("sprint", nargs="?")
    ap.add_argument("--tier", choices=["A", "B", "C"])
    ap.add_argument("--skip-rows", default="", metavar="ROW,ROW",
                    help="comma list of rows reported as SKIP, e.g. GATE,BOOT,EVIDENCE (track / fast-lane sprints)")
    ap.add_argument("--phase", choices=["build", "close"], default="close",
                    help="build: CLOSE steps and the summary/STATE rows do not fail (a BUILD session's check)")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args(argv)
    if a.selftest:
        return selftest()
    if not a.sprint:
        ap.print_help()
        return 2
    skip = [x.strip().upper() for x in a.skip_rows.split(",") if x.strip()]
    rep = check(a.sprint, a.tier, skip, a.phase)
    head = G.git("rev-parse", "--short", "HEAD").stdout.strip()
    print("DONE-CHECK %s at HEAD %s%s" % (a.sprint, head, " (phase build)" if a.phase == "build" else ""))
    for r in rep.rows:
        print(r)
    if rep.fails:
        print("DONE-CHECK %s FAIL (%d problems) -> status NOT DONE; fix the FAIL rows and re-run" % (a.sprint, rep.fails))
        return 1
    if a.phase == "build":
        print("DONE-CHECK %s BUILD PASS (closeout still to do: NEXT: CLOSE)" % a.sprint)
        return 0
    print("DONE-CHECK %s PASS" % a.sprint)
    return 0


# ------------------------------------------------------------------ self-test
def _w(root, rel_path, text):
    p = os.path.join(root, rel_path)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def _branch(repo):
    return subprocess.run(["git", "-C", repo, "rev-parse", "--abbrev-ref", "HEAD"],
                          capture_output=True, text=True).stdout.strip() or "master"


def selftest():
    tmp = tempfile.mkdtemp(prefix="guard_dc_")
    old_root = G.ROOT
    ok = True
    try:
        G.ROOT = tmp
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")

        def sh(*args):
            subprocess.run(["git", "-C", tmp] + list(args), check=True, capture_output=True, env=env)
        sh("init", "-q")
        sh("config", "core.hooksPath", "/nonexistent")
        _w(tmp, "docs/design/ASSET_LEDGER.md", "prior art\n")
        _w(tmp, "docs/progress/state/DECISIONS.md", "prior decisions\n")
        sh("add", "docs/design/ASSET_LEDGER.md", "docs/progress/state/DECISIONS.md")
        sh("commit", "-q", "-m", "fixture: unrelated baseline")
        _w(tmp, "docs/progress/STATE.md", "| Sprint | Title |\n|---|---|\n| T-1 | did a thing |\n| T-2 | track |\n")
        _w(tmp, "docs/progress/T-1_PLAN.md", "# T-1\n**Tier:** A\n### Files this sprint may change\n- `src/Foo.lua`\n- `tests/T_1_check.lua`\n\n## Steps\n- [x] one\n")
        _w(tmp, "src/Foo.lua", "local Foo = {}\nfunction Foo:Bar(x)\n\treturn x\nend\nreturn Foo\n")
        _w(tmp, "tests/T_1_check.lua", "-- negativeControl\nreturn {}\n")
        _w(tmp, "docs/progress/T-1_EVIDENCE_RAW.log", "BOOTLOG Boot complete a\nBOOTLOG Boot complete b\nGATE T-1 FAIL\nGATE T-1 PASS\n")
        _w(tmp, "docs/progress/T-1_SUMMARY.md", "# T-1\n**Status:** DONE\n\n## Files created\n- `src/Foo.lua`\n\n## Public API added\n```\nFoo:Bar(x: number) -> number\n```\n\n## Test results\n")
        sh("add", "-A")
        sh("commit", "-q", "-m", "T-1: test sprint")
        # 450 newer commits (a track that merged master in): the sprint's commit must still count
        br = _branch(tmp)
        parts = []
        for i in range(450):
            msg = "filler %03d" % i
            parts.append("commit refs/heads/%s\ncommitter t <t@t> %d +0000\ndata %d\n%s\n%s"
                         % (br, 1800000000 + i, len(msg), msg,
                            ("from refs/heads/%s^0\n" % br) if i == 0 else ""))
        subprocess.run(["git", "-C", tmp, "fast-import", "--quiet", "--force"],
                       input=("\n".join(parts) + "\n").encode(), check=True,
                       capture_output=True, env=env)
        sh("reset", "-q", "--hard")
        found = len(sprint_commits("T-1")) == 1
        print("SELFTEST %s sprint commit found behind 450 newer commits" % ("PASS" if found else "FAIL"))
        ok = ok and found
        r = check("T-1", None)
        good = r.fails == 0
        print("SELFTEST %s clean sprint passes (%d fails)" % ("PASS" if good else "FAIL", r.fails))
        if not good:
            print("\n".join(r.rows))
        ok = ok and good
        # --skip-rows: a track sprint has no gate, boot lines or evidence log;
        # skipped rows print SKIP and never FAIL, every other row still counts.
        _w(tmp, "docs/progress/T-2_PLAN.md", "# T-2\n**Tier:** A\n### Files this sprint may change\n- `src/Bar.lua`\n- `tests/T_2_check.lua`\n\n## Steps\n- [x] one\n")
        _w(tmp, "src/Bar.lua", "return {}\n")
        _w(tmp, "tests/T_2_check.lua", "-- negative control\nreturn {}\n")
        _w(tmp, "docs/progress/T-2_SUMMARY.md", "# T-2\n**Status:** NOT DONE\n\n## Test results\n")
        sh("add", "-A")
        sh("commit", "-q", "-m", "T-2: track sprint")
        plain = check("T-2", None)
        skipped = check("T-2", None, ["GATE", "BOOT", "EVIDENCE"])
        srows = "\n".join(skipped.rows)
        good = (plain.fails == 3 and skipped.fails == 0 and srows.count("\nSKIP ") + srows.startswith("SKIP ") == 3
                and "would be FAIL" in srows)
        print("SELFTEST %s --skip-rows GATE,BOOT,EVIDENCE (fails %d -> %d)" % ("PASS" if good else "FAIL", plain.fails, skipped.fails))
        if not good:
            print("\n".join(plain.rows) + "\n--\n" + srows)
        ok = ok and good
        bad = check("T-2", None, ["GATES"])
        good = any(r.startswith("NOTE") and "unknown row name(s) in --skip-rows: GATES" in r for r in bad.rows)
        print("SELFTEST %s --skip-rows names an unknown row" % ("PASS" if good else "FAIL"))
        ok = ok and good
        # Regression: generic closeout permission must not claim another sprint's WIP.
        def clean_is(expected, label):
            row = next(row for row in check("T-1", None).rows if "CLEAN" in row)
            good = row.startswith(expected)
            print("SELFTEST %s ownership: %s" % ("PASS" if good else "FAIL", label))
            if not good:
                print(row)
            return good

        _w(tmp, "docs/design/ASSET_LEDGER.md", "prior art WIP\n")
        _w(tmp, "docs/progress/state/DECISIONS.md", "prior decisions WIP\n")
        ok = clean_is("PASS", "unrelated shared WIP stays unowned") and ok
        original_source = G.read_text(os.path.join(tmp, "src/Foo.lua"))
        _w(tmp, "src/Foo.lua", "-- uncommitted declared sprint file\n")
        ok = clean_is("FAIL", "declared sprint file protected") and ok
        _w(tmp, "src/Foo.lua", original_source)
        # the sprint's own closeout docs and docs/memory never make CLEAN fail (closeout
        # order: summary -> commit -> done_check; the coordinator commits docs/memory itself).
        artifact = os.path.join(tmp, "docs/progress/T-1_EXTRA.md")
        _w(tmp, "docs/progress/T-1_EXTRA.md", "untracked sprint artifact\n")
        summary_text = G.read_text(os.path.join(tmp, "docs/progress/T-1_SUMMARY.md"))
        _w(tmp, "docs/progress/T-1_SUMMARY.md", summary_text + "edited after the commit\n")
        _w(tmp, "docs/memory/KNOWN_ISSUES.md", "coordinator memory, not yet committed\n")
        ok = clean_is("PASS", "closeout docs + docs/memory not counted") and ok
        rows = check("T-1", None).rows
        good = any(r.startswith("NOTE") and "CLEAN" in r and "T-1_EXTRA.md" in r and "docs/memory/" in r for r in rows)
        print("SELFTEST %s ownership: ignored files listed in a NOTE row" % ("PASS" if good else "FAIL"))
        ok = ok and good
        os.remove(artifact)  # Only this test's files inside its own temporary fixture.
        _w(tmp, "docs/progress/T-1_SUMMARY.md", summary_text)
        sh("add", "docs/memory/KNOWN_ISSUES.md")
        sh("commit", "-q", "-m", "T-1: memory notes from the coordinator")
        row = next(r for r in check("T-1", None).rows if " SCOPE " in r or r.startswith("PASS SCOPE") or r.startswith("FAIL SCOPE"))
        good = row.startswith("PASS")
        print("SELFTEST %s scope: docs/memory always allowed" % ("PASS" if good else "FAIL"))
        if not good:
            print(row)
        ok = ok and good
        sh("add", "docs/design/ASSET_LEDGER.md")
        sh("commit", "-q", "-m", "T-1: fixture ledger ownership")
        _w(tmp, "docs/design/ASSET_LEDGER.md", "uncommitted sprint-owned ledger edit\n")
        ok = clean_is("FAIL", "sprint-committed shared file protected") and ok
        _w(tmp, "docs/design/ASSET_LEDGER.md", "prior art WIP\n")
        # --phase build: open CLOSE steps and a missing summary do not fail a BUILD session
        _w(tmp, "docs/progress/T-3_PLAN.md", "# T-3\n**Tier:** A\n### Files this sprint may change\n- `src/Baz.lua`\n"
           "- `tests/checks/T_3_check.lua`\n\n## Steps\n- [x] build it\n- [ ] (CLOSE) summary from shipped code + STATE row\n"
           "- [ ] 9. `py -3 tools\\guard\\done_check.py T-3` -> PASS; one `T-3: closeout` commit\n")
        _w(tmp, "src/Baz.lua", "return {}\n")
        _w(tmp, "tests/checks/T_3_check.lua", "-- negative control\nreturn {}\n")  # the folder mount
        _w(tmp, "docs/progress/T-3_EVIDENCE_RAW.log", "Boot complete a\nBoot complete b\nGATE T-3 PASS\n")
        sh("add", "-A")
        sh("commit", "-q", "-m", "T-3: build")
        close_rep = check("T-3", None)
        build_rep = check("T-3", None, phase="build")
        brows = "\n".join(build_rep.rows)
        good = close_rep.fails >= 3 and build_rep.fails == 0 and "2 CLOSE step(s)" in brows
        print("SELFTEST %s --phase build ignores CLOSE steps + summary/STATE (fails %d -> %d)" % (
            "PASS" if good else "FAIL", close_rep.fails, build_rep.fails))
        if not good:
            print("\n".join(close_rep.rows) + "\n--\n" + brows)
        ok = ok and good
        good = any(r.startswith("PASS TEST") and "tests/checks/T_3_check.lua committed at HEAD" in r for r in build_rep.rows)
        print("SELFTEST %s TEST row finds a check in the tests/checks/ folder mount" % ("PASS" if good else "FAIL"))
        ok = ok and good
        _w(tmp, "docs/progress/T-3_PLAN.md", G.read_text(os.path.join(tmp, "docs/progress/T-3_PLAN.md")) + "- [ ] wire the remote\n")
        good = check("T-3", None, phase="build").fails == 1
        print("SELFTEST %s --phase build still fails an open BUILD step" % ("PASS" if good else "FAIL"))
        ok = ok and good
        # break things: phantom API, missing path, out-of-scope commit, unticked step, dirty file, over-long STATE row
        _w(tmp, "docs/progress/T-1_SUMMARY.md", "# T-1\n**Status:** COMPLETE\n\n- `src/Missing.lua`\n\n## Public API added\n```\nFoo:Reset() -> nil\n```\n\n## Test results\n")
        _w(tmp, "docs/other.md", "x\n")
        _w(tmp, "docs/progress/T-1_PLAN.md", "# T-1\n**Tier:** A\n### Files this sprint may change\n- `src/Foo.lua`\n- `tests/T_1_check.lua`\n\n## Steps\n- [ ] two\n")
        _w(tmp, "docs/progress/STATE.md", "| Sprint | Title |\n|---|---|\n| T-1 | " + "x" * 700 + " |\n")
        sh("add", "-A")
        sh("commit", "-q", "-m", "T-1: break it")
        _w(tmp, "src/Foo.lua", "-- dirty\n")
        r = check("T-1", None)
        joined = "\n".join(r.rows)
        for needle in ("NOT FOUND: Foo.Reset", "src/Missing.lua", "outside the plan list: docs/other.md",
                       "unticked", "uncommitted sprint files:  M src/Foo.lua", "Status 'COMPLETE'", "chars (limit 600"):
            hit = needle.replace("  ", " ") in joined.replace("  ", " ")
            print("SELFTEST %s detects: %s" % ("PASS" if hit else "FAIL", needle))
            ok = ok and hit
        if not ok:
            print(joined)
    finally:
        G.ROOT = old_root
        shutil.rmtree(tmp, ignore_errors=True)
    print("SELFTEST done_check %s" % ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
