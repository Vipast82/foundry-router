"""The plan files of a split sprint (sizing.py), in the form tools/guard/plan_new.py writes.

A part's plan is new; the sections that hold for the whole sprint (Needs, Read first, Skills, Stop
conditions) are taken from its plan as they are. The sprint's own plan gets one paragraph and keeps
every other byte."""

from __future__ import annotations

import re

from .plan_render import KEPT, check_file, section, whole

MARK = "**Split:**"


def _paths(files: list) -> str:
    return ", ".join(f"`{f}`" for f in files)


def part(text: str, tid: str, ids: list, n: int, size: dict, tier: str, high: bool = False) -> str:
    text = text.replace("\r\n", "\n")
    p = size["parts"][n]
    m = re.search(r"\*\*Depends on:\*\*[ \t]*([^\n]+)", text)
    above = (f"**Part {n + 1} of {len(ids)} of {tid}**, split by the coordinator before its start: {tid} was planned "
             f"at about {size['lines']} source lines. {tid} runs after its parts, builds what is left and proves the "
             f"whole. Its plan, `docs/progress/{tid}_PLAN.md`, says what the whole is; build only this part.")
    return whole(ids[n], p["title"], above, tier, ids[n - 1] if n else (m.group(1).strip() if m else "none"), high,
                 p["goal"], [f for f in p["files"] if f != check_file(tid)], {k: section(text, k) for k in KEPT},
                 p["build"], p["acceptance"], p["steps"])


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
