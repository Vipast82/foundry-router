"""A whole plan file written by code, in the form tools/guard/plan_new.py writes.

`whole` is that form. Two things fill it: a part of a split sprint (split_plan.py), and a sprint that is
planned anew after a big job of the watching Owner (`anew`; its fields come from owner_job_plans.py)."""

from __future__ import annotations

import re

KEPT = ("Needs", "Read first", "Skills", "Stop conditions")
ANEW = ("Goal", "Spec", "Acceptance", "Steps")                    # written anew from a model's fields


def section(text: str, name: str) -> str:
    """The section whose heading starts with `name`, with its heading; '' when there is none."""
    m = re.search(r"^##[ \t]+%s\b[^\n]*\n.*?(?=^##[ \t]|\Z)" % re.escape(name), text, re.M | re.S | re.I)
    return m.group(0).rstrip() + "\n" if m else ""


def check_id(sid: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "_", sid)


def check_file(sid: str) -> str:
    return f"tests/checks/{check_id(sid)}_check.lua"


def whole(sid: str, title: str, above: str, tier: str, deps: str, high: bool, goal: str, files: list, kept: dict,
          build: str, acceptance: list, steps: list) -> str:
    """`above`: what the plan says first about where it comes from; `kept`: section name -> its whole text."""
    fid, check = check_id(sid), check_file(sid)
    out = [
        f"# {sid} — {title} — PLAN", "", above,
        f"**Tier:** {tier} · **Depends on:** {deps}", *(["**Risk:** risk: high"] if high else []), "",
        "## Goal", goal, "",
        "## Files this sprint may change", *[f"- `{f}`" for f in files], f"- `{check}`", "",
        *[x for x in (kept.get(k, "") for k in KEPT[:3]) if x],
        "## Spec", build, "",
        "## Acceptance lines", *[f"{i}. C{i} {a}" for i, a in enumerate(acceptance, 1)], "",
        "## Steps (tick `[x]` + commit sha / evidence line as each finishes)",
        "- [ ] STEP 0 (first session only): one read of each Read-first item; log `DRIFT:` lines in "
        f"`docs/progress/{sid}_EVIDENCE_RAW.log`",
        *[f"- [ ] {s}" for s in steps],
        f"- [ ] `{check}`: one function per acceptance line + `negativeControl` (must FAIL)",
        "- [ ] Lune specs for any pure module touched (`lune run tests/lune/run.luau`), §32",
        f"- [ ] Gate: `tools\\gate.ps1 -Sprint {sid} -Files <...> -Suites {fid}_check -Tier {tier}` ... `-Finish` "
        f"-> `GATE {sid} PASS`",
        f"- [ ] Commit by explicit paths `{sid}: <title>`; check `git show --stat` + `git status --porcelain`",
        f"- [ ] `python tools/guard/done_check.py {sid} --phase build` -> PASS (BUILD ends here)",
        f"- [ ] (CLOSE) summary from shipped code + STATE row, committed as `{sid}: closeout`",
        f"- [ ] (CLOSE) `python tools/guard/done_check.py {sid}` -> `DONE-CHECK {sid} PASS`", "",
        kept.get(KEPT[3]) or "## Stop conditions\n- A file outside the list above -> a SCOPE_REQUEST, "
        "never an edit (§3).\n",
        "## Notes (facts verified this session, file:line - write here instead of re-reading)", "",
        "## STUCK log (checkpoint.py STOP-AND-REPLAN entries)", ""]
    return "\n".join(out)


def unkept(text: str) -> list:
    """The lines of an old plan that its new one does not take over and that nothing writes anew: what stands above
    the first heading, each section the form does not know or has a second time, words beside the files, Notes and
    the log, and everywhere the lines that say Models, Split, Out of scope or "verified inside"."""
    out, at, seen = [], "", set()
    for line in text.split("\n"):
        bare = line.strip()
        if line.startswith("## "):
            name = next((k for k in (*KEPT, *ANEW, "Files this sprint may change") if re.match(rf"##[ \t]+{k}\b", line, re.I)), "")
            at = "" if name in seen else name
            seen.add(name)
            if not at and not re.match(r"##[ \t]+(?:Notes|STUCK log)\b", line, re.I):
                out.append(line)
        elif not bare or not seen and (line.startswith("# ") or re.match(r"\W*(?:tier|depends on)\b|\W*risk\W*(?:risk:?\s*)?\w*\W*$", bare, re.I)):
            continue
        elif at in KEPT or at == "Files this sprint may change" and re.fullmatch(r"[-*]\s+`[^`]+`", bare):
            continue
        elif at not in ANEW or re.match(r"\W*(?:models|split|out of scope)\b\W*:", bare, re.I) or re.search(r"\bverified inside\b", bare, re.I):
            out.append(line)
    return out


def anew(text: str, tid: str, new: str, f: dict, files) -> tuple:
    """(the plan of `new`, which takes the place of `tid`, the lines of the old plan that were left out).

    Needs stays as it is. Of Read first, Skills and Stop conditions a line goes that names a path which is
    not there any more, or that has a sign nobody can see; the sprint's own files get its new id. What else the old plan
    says and the new one does not is named too (`unkept`).
    `files`: what is there (owner_job_plans.Tree)."""
    from ...owner_job_plans import own_paths, unseen
    from ...plancheck import check_paths
    text, kept, out = text.replace("\r\n", "\n"), {KEPT[0]: section(text.replace("\r\n", "\n"), KEPT[0])}, []
    for name in KEPT[1:]:
        lines = []
        for n, line in enumerate(section(text, name).splitlines()):
            line = own_paths(line, tid, new, files)
            if n and (unseen(line) or check_paths(line, new, "", f["files"], files)):
                out.append(line)
            else:
                lines.append(line)
        kept[name] = "\n".join(lines) + "\n" if any(x.strip() for x in lines[1:]) else ""
    above = (f"**Planned anew** in place of {tid}, whose plan no longer fitted the project. This plan stands by "
             f"itself; the old one is `docs/progress/{tid}_PLAN.md`.")
    return whole(new, f["title"], above, f["tier"], ", ".join(f["deps"]) or "none", f["high"], f["goal"],
                 [x for x in f["files"] if x != check_file(new)], kept, "\n".join(f"- {x}" for x in f["build"]),
                 f["acceptance"], f["steps"]), [*unkept(text), *out]
