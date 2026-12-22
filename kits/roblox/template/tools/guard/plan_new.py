#!/usr/bin/env python3
"""plan_new.py - scaffold a sprint plan (+ optional test skeleton) from its track-file block (§34, PB9).

Pre-filled sprints (GF-*, HK-* from the coordinator) already have docs/progress/<ID>_PLAN.md:
this tool never overwrites one. For every other sprint it turns the spec block into the plan
format the hooks and done_check.py expect, so the model starts from a checklist instead of
re-deriving the sprint from prose.

Usage (repo root):
  py -3 tools\\guard\\plan_new.py UI-1                  # writes docs/progress/UI-1_PLAN.md (if missing)
  py -3 tools\\guard\\plan_new.py UI-1 --check          # also writes tests/checks/UI_1_check.lua stubs (if missing)
  py -3 tools\\guard\\plan_new.py UI-1 --print          # print to the console only, write nothing
  py -3 tools\\guard\\plan_new.py UI-1 --set-next "step 4: wire the remote"
                                    # replaces the plan's NEXT line; the old NEXT (and any stacked
                                    # OLD NEXT lines) move to docs/progress/UI-1_PLAN_HISTORY.md
  py -3 tools\\guard\\plan_new.py --selftest
"""
import argparse
import datetime
import os
import re
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import guardlib as G  # noqa: E402

LABEL_RE = re.compile(r"\*\*([A-Z][A-Za-z /()\-]{1,40}?):\*\*")
PATH_RE = re.compile(r"`([^`\s]+)`")
PATH_EXT = re.compile(r"\.(lua|luau|md|py|ps1|json|txt|png|webp|csv|toml|html|ogg|wav|rbxm|fbx|blend)$")


def fields(block):
    out = {}
    body = block.split("\n", 1)[1] if "\n" in block else ""
    marks = list(LABEL_RE.finditer(body))
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(body)
        val = body[m.end():end].strip()
        val = re.sub(r"\s*[·.]\s*$", "", val).strip()
        key = m.group(1).strip().lower()
        out.setdefault(key, val)
    return out


def get(f, *names):
    for n in names:
        for k, v in f.items():
            if k.startswith(n):
                return v
    return ""


REPO_ROOTS = ("src/", "tests/", "tools/", "docs/", "assets/")


def deliverable_paths(text):
    """Backticked repo paths that the sprint creates/changes. Sources ("from `x/`") are skipped."""
    paths = []
    for m in PATH_RE.finditer(text):
        p = m.group(1).strip().rstrip(".,;")
        if p.startswith("http") or "<" in p or " " in p:
            continue
        if re.search(r"\bfrom\s*$", text[max(0, m.start() - 8):m.start()]):
            continue
        if not p.startswith(REPO_ROOTS) and p != "default.project.json":
            continue
        if "/" in p and (PATH_EXT.search(p) or p.endswith("/")) or p == "default.project.json":
            if p not in paths:
                paths.append(p)
    return paths


def split_items(text):
    parts = [x.strip(" .;") for x in re.split(r"\s+·\s+|\n\s*[-*]\s+|\n\s*\d+\.\s+", text) if x.strip(" .;")]
    return parts


def big_files(read_first):
    out = []
    for p in PATH_RE.findall(read_first):
        p = p.strip()
        fp = os.path.join(G.ROOT, p)
        if os.path.isfile(fp):
            with open(fp, "rb") as fh:
                n = fh.read().count(b"\n")
            if n > 300:
                out.append((p, n))
    return out


def build_plan(sid, tf, line_no, block):
    f = fields(block)
    title = block.split("\n", 1)[0].lstrip("#").strip()
    tier = (re.match(r"\s*([ABC])\b", get(f, "tier")) or [None, None])[1] or "A"
    fid = G.sprint_file_id(sid)
    deliv = get(f, "deliverables")
    accept = get(f, "acceptance")
    paths = deliverable_paths(deliv)
    if tier in ("A", "B"):
        # new checks live in the tests/checks/ folder mount: no default.project.json edit
        for extra in ("tests/checks/%s_check.lua" % fid,):
            if extra not in paths:
                paths.append(extra)
    acc_items = split_items(accept) or ["<FILL: no Acceptance line found in the block - ask the coordinator>"]
    del_items = split_items(deliv) or ["<FILL>"]
    head = G.git("rev-parse", "--short", "HEAD").stdout.strip() or "?"
    today = datetime.date.today().isoformat()
    L = []
    L.append("# %s — PLAN" % title)
    L.append("")
    L.append("**SCAFFOLDED by `tools/guard/plan_new.py` %s at HEAD %s from `%s` line %d.** A coordinator plan always wins over this. Fix every `<FILL>` in STEP 0 from the sprint block; the file list takes only files the block names (another file is a SCOPE_REQUEST, §3)." % (today, head, tf, line_no))
    L.append("**Tier:** %s · **Depends on:** %s" % (tier, get(f, "depends on") or "<FILL>"))
    L.append("")
    L.append("## Goal")
    L.append(get(f, "goal", "why") or "<FILL: one sentence from the block>")
    L.append("")
    L.append("## Files this sprint may change")
    named = [p for p in paths if p not in ("tests/checks/%s_check.lua" % fid, "default.project.json")]
    if not named:
        L.append("- `<FILL: only the src/ files the Deliverables name; none named = a SCOPE_REQUEST>`")
    for p in paths:
        note = "  <- only if the test needs a Rojo mount; delete otherwise" if p == "default.project.json" else ""
        L.append("- `%s`%s" % (p, note))
    L.append("")
    # The coordinator reads this block (words after the heading line) to switch services on:
    # audio = Media_Gen audio tools; images = new 2D (the coordinator asks the owner first).
    L.append("## Needs (services this sprint uses: none, or e.g. audio, images; images = the coordinator asks the owner first)")
    L.append("none")
    L.append("")
    L.append("## Read first (only these, §2)")
    L.append(get(f, "read first") or "<FILL>")
    bf = big_files(get(f, "read first"))
    if bf:
        L.append("")
        L.append("Over 300 lines - outline first, then read ranges (`python tools/guard/outline.py <file>`):")
        for p, n in bf:
            L.append("- `%s` (%d lines)" % (p, n))
    L.append("")
    L.append("## Spec (copied from the block - the block wins if they differ)")
    L.append(get(f, "spec") or "(none in block)")
    oos = get(f, "out of scope")
    if oos:
        L.append("")
        L.append("**Out of scope:** " + oos)
    L.append("")
    L.append("## Acceptance lines (each = one `PASS:`/`FAIL:` line in `tests/checks/%s_check.lua`)" % fid)
    for i, a in enumerate(acc_items, 1):
        L.append("%d. C%d %s" % (i, i, a))
    L.append("")
    L.append("## Steps (tick `[x]` + commit sha / evidence line as each finishes - after compaction this list IS your memory)")
    L.append("- [ ] STEP 0 (first session only): one read of each Read-first item; log `DRIFT:` lines in `docs/progress/%s_EVIDENCE_RAW.log`; fix every `<FILL>` here from the block (never a file it does not name)" % sid)
    for d in del_items:
        L.append("- [ ] %s" % d[:220])
    if tier in ("A", "B"):
        L.append("- [ ] `tests/checks/%s_check.lua` (folder mount: no project-file change, no Rojo restart): one function per acceptance line + `negativeControl` (must FAIL) - write the test before or with the code (§8)" % fid)
        L.append("- [ ] Lune specs for any pure module touched (`lune run tests/lune/run.luau`), §32")
        L.append("- [ ] Gate: `tools/gate.ps1 -Sprint %s -Files <...> -Suites %s_check -Tier %s` ... `-Finish` -> `GATE %s PASS`" % (sid, fid, tier, sid))
    else:
        L.append("- [ ] Must-pass checklist + numbers per asset (Tier C test), `git diff --stat -- src tests` quoted empty")
    L.append("- [ ] Commit by explicit paths `%s: <title>`; check `git show --stat` + `git status --porcelain` (report sha + files, §18)" % sid)
    L.append("- [ ] `python tools/guard/done_check.py %s --phase build` -> PASS (BUILD ends here: NOT DONE, `NEXT: CLOSE`)" % sid)
    L.append("- [ ] (CLOSE) summary FROM SHIPPED CODE + STATE row (<= 600 chars), committed as `%s: closeout`" % sid)
    L.append("- [ ] (CLOSE) New API, decisions, known issues: `MEMORY_NOTE` lines (<= 400 chars each) in the final report (never edit docs/memory or docs/progress/state)")
    L.append("- [ ] (CLOSE) `python tools/guard/done_check.py %s` -> `DONE-CHECK %s PASS`; paste it in the final report (sessions never push)" % (sid, sid))
    L.append("")
    L.append("## Stop conditions")
    L.append("- A file outside the list above -> a SCOPE_REQUEST, never an edit (§3).")
    L.append("- A Roblox API you can't verify in docs -> stop, BLOCKED (§4).")
    L.append("- checkpoint.py says STOP-AND-REPLAN twice for the same problem -> BLOCKED (§10, §34).")
    L.append("- Anything only the owner can do -> BLOCKED, `blocker_kind: user_action`, exact steps, after all independent work (§10).")
    L.append("")
    L.append("## Notes (facts verified this session, file:line - write here instead of re-reading)")
    L.append("")
    L.append("## STUCK log (checkpoint.py STOP-AND-REPLAN entries)")
    L.append("")
    return "\n".join(L) + "\n", fid, acc_items, tier


def build_check(sid, fid, acc_items):
    tpl_p = os.path.join(G.ROOT, "docs", "playbooks", "templates", "check_template.lua")
    if not os.path.isfile(tpl_p):
        return None
    t = G.read_text(tpl_p).replace("<ID>", fid)
    stubs = []
    for i, a in enumerate(acc_items, 1):
        name = re.sub(r"[^A-Za-z0-9]+", "_", a.lower()).strip("_")[:32] or "criterion"
        text = a.replace('"', "'")[:140]
        stubs.append(
            "    function M.c%d_%s(player)\n"
            "        local out = {}\n"
            "        -- arrange -> act through the PRODUCTION path -> assert (never a test double alone, §16)\n"
            "        check(out, \"C%d %s\", false, \"not implemented\")\n"
            "        return table.concat(out, \"\\n\")\n"
            "    end\n" % (i, name, i, text))
    rx = re.compile(r"    function M\.c1_example\(player\).*?\n    end\n", re.S)
    if rx.search(t):
        t = rx.sub(lambda _m: "\n".join(stubs), t, count=1)
    return t


NEXT_RE = re.compile(r"^NEXT\b")
OLD_NEXT_RE = re.compile(r"^OLD NEXT\b")


def set_next(sid, text, root=None):
    """Replace the plan's one NEXT line; move the old NEXT and every stacked OLD NEXT / extra NEXT
    line to docs/progress/<ID>_PLAN_HISTORY.md (one plan once had 18 OLD NEXT lines,
    53 KB, re-read by every session). Returns (code, message)."""
    root = root or G.ROOT
    plan_p = os.path.join(root, "docs", "progress", sid + "_PLAN.md")
    if not os.path.isfile(plan_p):
        return 1, "SET-NEXT %s: no docs/progress/%s_PLAN.md" % (sid, sid)
    raw = open(plan_p, "rb").read().decode("utf-8")
    eol = "\r\n" if "\r\n" in raw else "\n"
    lines = raw.split(eol)
    head = G.git("rev-parse", "--short", "HEAD").stdout.strip() or "?"
    stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    text = " ".join(text.split())
    new_line = text if NEXT_RE.match(text) else "NEXT (%s, HEAD %s): %s" % (stamp, head, text)
    moved, out, placed = [], [], False
    for line in lines:
        if NEXT_RE.match(line) or OLD_NEXT_RE.match(line):
            moved.append(line)
            if not placed and NEXT_RE.match(line):
                out.append(new_line)
                placed = True
            continue
        out.append(line)
    if not placed:
        # no NEXT line yet: put it right after the Steps list (before the next ## heading)
        at, in_steps = len(out), False
        for i, line in enumerate(out):
            if line.startswith("## Steps"):
                in_steps = True
            elif in_steps and line.startswith("## "):
                at = i
                break
        out[at:at] = [new_line, ""]
    tidy = []  # collapse the blank lines the moved lines leave behind
    for line in out:
        if line.strip() == "" and tidy and tidy[-1].strip() == "":
            continue
        tidy.append(line)
    body = eol.join(tidy).encode("utf-8")
    with open(plan_p, "wb") as fh:
        fh.write(body)
    hist_p = os.path.join(root, "docs", "progress", sid + "_PLAN_HISTORY.md")
    if moved:
        new_file = not os.path.exists(hist_p)
        with open(hist_p, "a", encoding="utf-8", newline="\n") as fh:
            if new_file:
                fh.write("# %s plan history\n\nOld `NEXT:` lines moved out of `%s_PLAN.md` by `plan_new.py --set-next`"
                         " (read only when the plan's NEXT line is not enough).\n" % (sid, sid))
            fh.write("\n## moved %s (HEAD %s)\n" % (stamp, head))
            for line in moved:
                fh.write(line.rstrip("\r") + "\n")
    return 0, "SET-NEXT %s: NEXT replaced; %d old line(s) -> %s; plan %d -> %d bytes" % (
        sid, len(moved), G.rel(hist_p), len(raw.encode("utf-8")), len(body))


def main(argv=None):
    G.force_utf8_stdout()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("sprint", nargs="?")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--print", dest="print_only", action="store_true")
    ap.add_argument("--set-next", metavar="TEXT",
                    help="replace the plan's NEXT line; old NEXT / OLD NEXT lines move to <ID>_PLAN_HISTORY.md")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args(argv)
    if a.selftest:
        return selftest()
    if not a.sprint:
        ap.print_help()
        return 2
    if a.set_next is not None:
        code, msg = set_next(a.sprint, a.set_next)
        print(msg)
        return code
    tf, line_no, block = G.find_sprint_block(a.sprint)
    if not block:
        print("PLAN-NEW %s: no '### %s' block in %s" % (a.sprint, a.sprint, ", ".join(G.track_files() or G.TRACK_GLOBS)))
        return 1
    plan, fid, acc, tier = build_plan(a.sprint, tf, line_no, block)
    plan_p = os.path.join(G.ROOT, "docs", "progress", a.sprint + "_PLAN.md")
    if a.print_only:
        print(plan)
        return 0
    if os.path.exists(plan_p):
        print("PLAN-NEW %s: %s already exists - read it and do its STEP 0 (never overwritten)" % (a.sprint, G.rel(plan_p)))
    else:
        with open(plan_p, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(plan)
        print("PLAN-NEW %s: wrote %s (tier %s, %d acceptance lines) from %s:%d" % (a.sprint, G.rel(plan_p), tier, len(acc), tf, line_no))
    if a.check and tier in ("A", "B"):
        cp = os.path.join(G.ROOT, "tests", "checks", fid + "_check.lua")
        if os.path.exists(cp):
            print("PLAN-NEW %s: %s exists - not touched" % (a.sprint, G.rel(cp)))
        else:
            body = build_check(a.sprint, fid, acc)
            if body:
                with open(cp, "w", encoding="utf-8", newline="\n") as fh:
                    fh.write(body)
                print("PLAN-NEW %s: wrote %s with %d FAILing stubs (fill them; they must FAIL until implemented)" % (a.sprint, G.rel(cp), len(acc)))
    return 0


def selftest():
    block = ("### X-1 — Demo sprint\n**Tier:** B · **Depends on:** X-0 · **Regression:** subset `ui`\n"
             "**Read first:** `src/A.lua`; AGENT_RULES §20.\n"
             "**Deliverables:** `src/client/UI/Kit/` <- Theme, Widgets · `src/client/UI/Kit/Gallery.lua` (dev only)\n"
             "**Spec:** do the thing.\n**Acceptance:** gallery passes the checker at 5 sizes · 20x open/close leaks nothing\n")
    f = fields(block)
    ok = True
    old = G.ROOT
    G.ROOT = tempfile.mkdtemp(prefix="guard_pn_")
    try:
        plan, fid, acc, tier = build_plan("X-1", "docs/SPRINTS_UI.md", 1, block)
    finally:
        G.ROOT = old
    checks = [
        ("tier parsed B", tier == "B"),
        ("depends parsed", get(f, "depends on").startswith("X-0")),
        ("2 acceptance lines", len(acc) == 2),
        ("dir deliverable listed", "- `src/client/UI/Kit/`" in plan),
        ("file deliverable listed", "- `src/client/UI/Kit/Gallery.lua`" in plan),
        ("test file listed in tests/checks/", "- `tests/checks/X_1_check.lua`" in plan),
        ("no default.project.json line", "default.project.json" not in plan),
        ("hook-parsable heading", "## Files this sprint may change" in plan),
        ("done_check step", "done_check.py X-1" in plan),
        ("needs block defaults to none", "## Needs" in plan and "\n## Needs" in plan
         and plan.split("## Needs", 1)[1].split("\n", 2)[1].strip() == "none"),
        ("check stubs build", (build_check("X-1", fid, acc) or "x").count("not implemented") >= 2 or not os.path.isfile(
            os.path.join(G.ROOT, "docs", "playbooks", "templates", "check_template.lua"))),
    ]
    # --set-next: one NEXT line stays, the old NEXT + stacked OLD NEXT lines move to the history file
    tmp = tempfile.mkdtemp(prefix="guard_pn_")
    os.makedirs(os.path.join(tmp, "docs", "progress"))
    pp = os.path.join(tmp, "docs", "progress", "X-1_PLAN.md")
    with open(pp, "wb") as fh:
        fh.write(b"# X-1\r\n## Steps\r\n- [x] one\r\n\r\nNEXT: old one\r\n\r\nOLD NEXT: older\r\n\r\nOLD NEXT: oldest\r\n\r\n## Notes\r\n")
    code, _msg = set_next("X-1", "do step two", root=tmp)
    after = open(pp, "rb").read().decode("utf-8")
    hist = open(os.path.join(tmp, "docs", "progress", "X-1_PLAN_HISTORY.md"), encoding="utf-8").read()
    checks += [
        ("set-next: one NEXT line, no OLD NEXT", code == 0 and after.count("NEXT") == 1 and "do step two" in after
         and "OLD NEXT" not in after),
        ("set-next: keeps CRLF and the headings", "\r\n## Notes" in after and "\n\n\n" not in after.replace("\r", "")),
        ("set-next: history has the 3 old lines", all(x in hist for x in ("NEXT: old one", "OLD NEXT: older", "OLD NEXT: oldest"))),
    ]
    with open(pp, "wb") as fh:
        fh.write(b"# X-1\n## Steps\n- [x] one\n\n## Notes\n")
    set_next("X-1", "first", root=tmp)
    after = open(pp, encoding="utf-8").read()
    checks.append(("set-next: inserts after Steps when none", after.index("NEXT (") < after.index("## Notes")))
    for name, good in checks:
        print("SELFTEST %s %s" % ("PASS" if good else "FAIL", name))
        ok = ok and good
    print("SELFTEST plan_new %s" % ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
