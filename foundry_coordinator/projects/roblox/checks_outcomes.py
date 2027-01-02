"""How a Roblox sprint's agreed checks came out (checks_done.py asks; the adapter's
`checks_outcomes` says what is asked and answered).

Lune prints `PASS: <spec> :: <test>` or `FAIL: <spec> :: <test> — why` for each test. In the
negative run every test must fail: there a FAIL line is the good one. A Studio check prints its
lines under the CALL that ran it, in the sprint's evidence log."""
from __future__ import annotations

import os
import re

from ...adapters.base import FAIL, PASS, UNKNOWN
from ...checks_done import OWED, SILENT, _word

_LINE = re.compile(r"(?m)^(PASS|FAIL): (\S+) :: ([^\r\n]*)")
_CALL = re.compile(r"^CALL (\d+) \[vm=\w+\]")
_END = re.compile(r"^(?:CALL \d+ |SUITE \S+ |=== |GATE |R\d\w* |POST-PLAY |(?:PASS|FAIL|SKIP): GATE )")


def outcomes(a, spec, head: str, want: dict, results: list, track: bool, run_as: str) -> dict:
    out = {}
    for path, labels in want.items():
        name = os.path.basename(path)
        if path.startswith("tests/lune/") and a._LUNE_CHECK.match(path):
            negative = path.startswith("tests/lune/negative/")
            got = _lune(a, head, results, re.sub(r"(?:\.spec)?\.luau\Z", "", name), labels, negative)
        elif name == re.sub(r"[^A-Za-z0-9]", "_", spec.task_id) + "_check.lua":
            got = {lab: (OWED, "its Studio check runs when the track is merged") for lab in labels} \
                if track else _studio(a, spec, head, path, labels, run_as)
        else:
            continue
        out.update({(path, lab): r for lab, r in got.items()})
    return out


def _by_label(rows: list, labels: dict, what: str) -> dict:
    """{label: (result, why)} from [(good, text)], one entry per printed line of one file. `good`
    None: a FAIL line of a check that has failures by design; whether it is one of those, only a
    reader can tell."""
    out, bad = {}, [x for ok, x in rows if ok is False]
    for lab, in_code in labels.items():
        mine = [(ok, x) for ok, x in rows if _word(lab).search(x)]
        red = [x for ok, x in mine if ok is False]
        maybe = [x for ok, x in mine if ok is None]
        if red:
            out[lab] = (FAIL, f"{what}: {red[0].strip()[:140]}")
        elif maybe:
            out[lab] = (SILENT, f"{what} has failures by design and the gate counted as many as it expects; "
                                f"a FAIL line names {lab}: {maybe[0].strip()[:100]}")
        elif mine:
            out[lab] = (PASS, "")
        elif bad:
            out[lab] = (FAIL, f"{what}: {bad[0].strip()[:140]}")
        elif not rows:
            out[lab] = (FAIL, f"{what} printed no result")
        else:                            # green, and nothing printed says what of it is this point
            out[lab] = (SILENT, f"{what} passed, but no line of it names {lab}"
                        + ("" if in_code else " (only a comment does)"))
    return out


def _lune(a, head: str, results: list, spec_name: str, labels: dict, negative: bool) -> dict:
    check = f"{a.CHECK_PREFIX}.lune" + ("_negative" if negative else "")
    row = next((r for r in results if r.check == check and r.revision in ("", head)), None)
    text = None
    if row is not None and row.evidence:
        try:
            with open(row.evidence, encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError:
            pass
    if text is None:
        why = "the Lune run has no result here" + (f" ({str(row.detail)[:120]})" if row is not None else "")
        return {lab: (UNKNOWN, why) for lab in labels}
    src = re.search(r"carried from a run at ([0-9a-f]{7,40})", str(row.detail or ""))
    good = "FAIL" if negative else "PASS"
    rows = [(r == good, x) for r, s, x in _LINE.findall(text)
            if s == spec_name and not (negative and x.startswith("<"))]
    if not rows and row.result == UNKNOWN:
        return {lab: (UNKNOWN, f"the Lune run did not end ({str(row.detail)[:120]})") for lab in labels}
    got = _by_label(rows, labels, "its negative control" if negative else "its Lune spec")
    return {lab: (r, "nothing the Lune specs can read changed since", src.group(1)[:12]) if src and r == PASS
            else (r, why) for lab, (r, why) in got.items()}


def _studio(a, spec, head: str, path: str, labels: dict, run_as: str) -> dict:
    """From the last gate that is bound to `head`: this check's own lines there."""
    module = os.path.basename(path)[:-len(".lua")]
    all_of = lambda r, why: {lab: (r, why) for lab in labels}     # noqa: E731
    of = a.describe(run_as) if run_as and run_as != spec.task_id else spec
    row = a._gate_binding(of, head)
    if row.result != PASS:
        return all_of(UNKNOWN if row.result == UNKNOWN else FAIL, f"its Studio check: {row.detail}"[:200])
    log = a._ws().show_at(head, f"docs/progress/{of.task_id}_EVIDENCE_RAW.log") or ""
    block = last_gate(log, of.task_id)
    index = a.checks_index_row(spec, head) or {}
    sid = str(index.get("id") or "")
    said = [x for x in block if sid and re.match(r"(?:PASS|FAIL|SKIP): GATE suite " + re.escape(sid) + r"(?:\s|$)", x)]
    if said and said[-1].startswith("SKIP"):
        return all_of(UNKNOWN, f"its Studio check was not run: {said[-1][:140]}")
    if said and said[-1].startswith("FAIL"):
        return all_of(FAIL, f"its Studio check: {said[-1][:140]}")
    fails = bool(int(index.get("fails") or 0))
    if said and "CARRIED from" in said[-1]:
        src = _from(said[-1])                # as the gate did it: from the run it took the pass from
        why = _not_covered(a, src, head, path, sid)
        if why:
            return all_of(FAIL, f"the gate carried its pass over from {src[:12] or 'an unknown commit'}, but {why}: "
                                "have this check run again")
        # a pass that is carried over says no more than the run it comes from printed
        src, rows = _source_run(a, of.task_id, head, src, sid, module)
        got = _by_label([(ok or None, x) if fails else (ok, x) for ok, x in rows], labels, "its Studio check")
        return {lab: (PASS, "carried over by the gate's rule", src[:12]) if got[lab][0] == PASS else
                (SILENT, f"the gate carried its pass over from {src[:12]}, and "
                 + (f"no line of that run shows {lab}" if rows else "what that run printed is not at hand"))
                for lab in labels}
    rows = _own_lines(block, module)
    if not rows:
        return all_of(FAIL, "its Studio check printed no result in the last gate")
    if fails and said:
        # a negative step of this check must print its FAIL. The gate counted them and passed, but
        # the right number can also be a real failure and a negative step that failed to fail
        rows = [(ok or None, x) for ok, x in rows]
    return _by_label(rows, labels, "its Studio check")


def _from(line: str) -> str:
    """The commit a "CARRIED from" line names (not a sprint's id that looks like one)."""
    m = re.search(r"CARRIED from ([0-9a-f]{7,40})(?![0-9A-Za-z-])", line)
    return m.group(1) if m else ""


def _source_run(a, task_id: str, head: str, src: str, sid: str, module: str) -> tuple:
    """(the commit this check really ran at, its own lines there) for a pass that was carried over from
    `src`: that gate may have carried it over itself. From the evidence log, as it is now and as it
    was committed before; no lines where they are not at hand."""
    ws, rel = a._ws(), f"docs/progress/{task_id}_EVIDENCE_RAW.log"
    kept = a.__dict__.setdefault("_source_runs", {})
    key = (task_id, head, src, sid, module)
    if key in kept:
        return kept[key]
    revs = dict.fromkeys([head, *ws.run("rev-list", "-n", "40", head, "--", rel, check=False).split()])
    read: dict = {}
    seen, rows = set(), []
    while src and src not in seen and not rows:
        seen.add(src)
        on = ""
        for rev in revs:
            if rev not in read:
                read[rev] = [x for x in _gates(ws.show_at(rev, rel) or "", task_id) if x[0]]
            for at, lines in reversed(read[rev]):
                if at.startswith(src) or src.startswith(at):
                    rows = rows or _own_lines(lines, module)
                    on = on or next((c for x in lines if x.startswith(f"PASS: GATE suite {sid} ") and (
                        c := _from(x)) and not (c.startswith(src) or src.startswith(c))), "")
            if rows:
                break
        src = src if rows or not on else on
    if len(kept) > 200:
        kept.clear()
    kept[key] = (src, rows)
    return kept[key]


def _not_covered(a, src: str, head: str, check: str, sid: str) -> str:
    """Why a pass the gate carried over from `src` does not count at `head` ("" = it does): the
    gate's own rule (studio_gate.past_use), asked again here."""
    from . import studio_gate as SG
    seen = a.__dict__.setdefault("_carried_seen", {})
    key = (src, head, sid, check)
    if key in seen:
        return seen[key]
    ws, repo = a._ws(), a.p.workspace
    if not src or not ws.run("rev-parse", "--verify", "-q", src + "^{commit}", check=False).strip():
        return "that is no commit here"
    changed = ws.changed_files(src, head)
    from ... import keepalive
    with keepalive.busy(f"carried check {sid}", 600):
        index = SG.load_index(repo, head)
        got = SG.past_use(changed, index, SG.suite_reader(repo, head),
                          lambda code: SG.suite_inputs(repo, head, index, sorted(code)))
    runs = [f for f in changed if f == check or f in SG.Gate.CARRY_INVALIDATORS or f.startswith(SG.Gate.CARRY_FOLDERS)]
    moved = ", ".join((got[0] if got else changed)[:3])
    why = ""
    if got is None or (runs and (got[1] is None or sid in got[1])):
        why = f"{', '.join(runs[:3])} changed since"
    elif got[1] is None:
        why = f"it cannot be told whether it covers what changed since ({moved})"
    elif sid in got[1]:
        why = f"something it covers changed since ({moved})"
    if len(seen) > 200:
        seen.clear()
    seen[key] = why
    return why


def missing_run(a, spec, head: str, paths: list, results: list):
    """What has to run so that these agreed files have an outcome here: the Lune suite for a
    sprint whose tier does not run it (None = nothing)."""
    names = {f"{a.CHECK_PREFIX}.lune", f"{a.CHECK_PREFIX}.lune_negative"}
    if any(p.startswith("tests/lune/") and a._LUNE_CHECK.match(p) for p in paths) and not any(
            r.check in names and r.revision in ("", head) for r in results):
        return lambda: a._lune(spec, head)
    return None


# what runs the agreed checks of a game: a change there can change what a pass means
BEHIND = ("tests/GateRunner.lua", "tests/lib/", "tests/lune/run.luau", "default.project.json")


def _gates(log: str, task_id: str) -> list:
    """[(the commit it ran at ("" = it names none), its lines)] of every gate run that has a verdict."""
    lines = log.splitlines()
    verdicts = [i for i, x in enumerate(lines) if re.match(r"GATE %s (?:PASS|FAIL)\b" % re.escape(task_id), x)]
    out, begin = [], 0
    for end in verdicts:
        heads = [(i, m.group(1)) for i in range(begin, end)
                 if (m := re.match(r"PASS: GATE HEAD ([0-9a-f]{7,40})", lines[i]))]
        begin = end + 1
        if not heads:
            out.append(("", []))
            continue
        at, first = heads[-1][1], heads[-1][0]
        for i, sha in reversed(heads):
            if not (sha.startswith(at) or at.startswith(sha)):
                break
            first = i
        out.append((at, lines[first:end + 1]))
    return out


def last_gate(log: str, task_id: str) -> list:
    """The lines of the last gate run that has a verdict: from its first line with the commit it
    ran at. What an earlier run printed at another commit is not in it."""
    got = _gates(log, task_id)
    return got[-1][1] if got else []


def _own_lines(block: list, module: str) -> list:
    """[(passed, text)] of the CALLs that ran this check; a CALL that was made again counts as it
    came out the last time."""
    calls, cur = {}, None
    own = re.compile(r"(?<![A-Za-z0-9_])" + re.escape(module) + r"(?![A-Za-z0-9_])")
    for x in block:
        m = _CALL.match(x)
        if m:
            cur = None
            if own.search(x):
                cur = calls[int(m.group(1))] = []
            continue
        if _END.match(x):
            cur = None
        elif cur is not None and (r := re.match(r"(PASS|FAIL): (.*)", x)):
            cur.append((r.group(1) == "PASS", r.group(2)))
    return [x for n in sorted(calls) for x in calls[n]]
