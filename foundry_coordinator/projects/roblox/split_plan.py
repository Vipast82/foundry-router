"""The plan files of a split sprint (sizing.py), in the form tools/guard/plan_new.py writes.

A part's plan is new; the sections that hold for the whole sprint (Needs, Read first, Skills, Stop
conditions) are taken from its plan as they are. The sprint's own plan gets one paragraph and keeps
every other byte."""

from __future__ import annotations

import re

KEPT = ("Needs", "Read first", "Skills", "Stop conditions")
MARK = "**Split:**"


def _section(text: str, name: str) -> str:
    """The section whose heading starts with `name`, with its heading; '' when there is none."""
    m = re.search(r"^##[ \t]+%s\b[^\n]*\n.*?(?=^##[ \t]|\Z)" % re.escape(name), text, re.M | re.S | re.I)
    return m.group(0).rstrip() + "\n" if m else ""


def _paths(files: list) -> str:
    return ", ".join(f"`{f}`" for f in files)


def part(text: str, tid: str, ids: list, n: int, size: dict, tier: str, high: bool = False) -> str:
    text = text.replace("\r\n", "\n")
    sid, p = ids[n], size["parts"][n]
    fid = re.sub(r"[^A-Za-z0-9]", "_", sid)
    check = f"tests/checks/{fid}_check.lua"
    parent = f"tests/checks/{re.sub(r'[^A-Za-z0-9]', '_', tid)}_check.lua"
    files = [f for f in p["files"] if f != parent]
    m = re.search(r"\*\*Depends on:\*\*[ \t]*([^\n]+)", text)
    deps = ids[n - 1] if n else (m.group(1).strip() if m else "none")
    out = [
        f"# {sid} — {p['title']} — PLAN", "",
        f"**Part {n + 1} of {len(ids)} of {tid}**, split by the coordinator before its start: {tid} was planned "
        f"at about {size['lines']} source lines. {tid} runs after its parts, builds what is left and proves the "
        f"whole. Its plan, `docs/progress/{tid}_PLAN.md`, says what the whole is; build only this part.",
        f"**Tier:** {tier} · **Depends on:** {deps}", *(["**Risk:** risk: high"] if high else []), "",
        "## Goal", p["goal"], "",
        "## Files this sprint may change", *[f"- `{f}`" for f in files], f"- `{check}`", "",
        *[x for x in (_section(text, k) for k in KEPT[:3]) if x],
        "## Spec", p["build"], "",
        "## Acceptance lines", *[f"{i}. C{i} {a}" for i, a in enumerate(p["acceptance"], 1)], "",
        "## Steps (tick `[x]` + commit sha / evidence line as each finishes)",
        "- [ ] STEP 0 (first session only): one read of each Read-first item; log `DRIFT:` lines in "
        f"`docs/progress/{sid}_EVIDENCE_RAW.log`",
        *[f"- [ ] {s}" for s in p["steps"]],
        f"- [ ] `{check}`: one function per acceptance line + `negativeControl` (must FAIL)",
        "- [ ] Lune specs for any pure module touched (`lune run tests/lune/run.luau`), §32",
        f"- [ ] Gate: `tools\\gate.ps1 -Sprint {sid} -Files <...> -Suites {fid}_check -Tier {tier}` ... `-Finish` "
        f"-> `GATE {sid} PASS`",
        f"- [ ] Commit by explicit paths `{sid}: <title>`; check `git show --stat` + `git status --porcelain`",
        f"- [ ] `py -3 tools\\guard\\done_check.py {sid} --phase build` -> PASS (BUILD ends here)",
        f"- [ ] (CLOSE) summary from shipped code + STATE row, committed as `{sid}: closeout`",
        f"- [ ] (CLOSE) `py -3 tools\\guard\\done_check.py {sid}` -> `DONE-CHECK {sid} PASS`", "",
        _section(text, KEPT[3]) or "## Stop conditions\n- A file outside the list above -> a SCOPE_REQUEST, "
        "never an edit (§3).\n",
        "## Notes (facts verified this session, file:line - write here instead of re-reading)", "",
        "## STUCK log (checkpoint.py STOP-AND-REPLAN entries)", ""]
    return "\n".join(out)


def rest(text: str, ids: list, size: dict) -> str:
    """The sprint's own plan with one paragraph more, at the end of its Goal (the reviewer reads that
    too), else before its file list."""
    if MARK in text:
        return text
    nl = "\r\n" if text.count("\r\n") * 2 > text.count("\n") else "\n"
    built = "; ".join(f"{i} ({p['title']}: {_paths(p['files'])})" for i, p in zip(ids, size["parts"]))
    para = (f"{MARK} this sprint was planned at about {size['lines']} source lines, so these parts ran before "
            f"it: {built}. Each was built, tested and reviewed when docs/progress has its summary: look at what is "
            f"there and do not build it again. A part without a summary was not built: build it here. Left for this sprint: {size['rest']} Then prove every acceptance line below, "
            "also for what the parts built.")
    lines = text.split("\n")
    at = next((i for i, l in enumerate(lines) if re.match(r"^##[ \t]+Goal\b", l)), None)
    if at is not None:
        at = next((i for i in range(at + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
    else:
        at = next((i for i, l in enumerate(lines)
                   if re.match(r"^#{2,4}\s+Files this sprint may change", l, re.I)), len(lines))
    cr = nl[:-1]
    lines[at:at] = [para + cr, cr]
    return "\n".join(lines)
