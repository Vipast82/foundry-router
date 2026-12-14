#!/usr/bin/env python
"""ledger.py — read and update docs/design/ASSET_LEDGER.md one row at a time.

Usage
  python tools/assets/ledger.py get <ID>
  python tools/assets/ledger.py set <ID> <status> [--sprint T-02] [--assetid 123] [--note "text"] [--force] [--dry-run]
  python tools/assets/ledger.py list [--status not-started] [--sprint T-02] [--prefix SFX-]
  python tools/assets/ledger.py check
  python tools/assets/ledger.py --selftest
  (--file <path> on any command to use another ledger file)

Guarantees (why this beats hand-editing)
  * Only the one row's cells change; every other byte — including CRLF vs LF line endings,
    which the bible/ledger currently use mixed between editors — is written back unchanged.
  * Status must be one of the ledger's vocabulary words.
  * Status only moves FORWARD (not-started → checklist-written → concept → concept-approved →
    model → in-engine-verified → uploaded); going back, or to/from deferred-post-launch, needs
    --force and a --note saying why.
  * `uploaded` needs a numeric --assetid (or one already in the row).
  * --note appends "; <note> (<date>)" to the Notes cell; it never replaces earlier notes.
  * `check` verifies: vocabulary, unique IDs, every row except deferred-post-launch has a sprint, the "Rows: N" header matches,
    every uploaded row has an asset id. Run it before committing a ledger change.
"""
import argparse
import datetime
import json
import os
import re
import sys

DEFAULT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "docs", "design", "ASSET_LEDGER.md")
ORDER = ["not-started", "checklist-written", "concept", "concept-approved", "model", "in-engine-verified", "uploaded"]
VOCAB = ORDER + ["deferred-post-launch"]
ROW_RE = re.compile(r"^\| ([A-Z][A-Z0-9]*(?:-[A-Z0-9_]+)+) \|")
COLS = ["ID", "Category", "Batch", "Status", "Sprint", "Roblox Asset ID", "Notes"]


def load(path):
    with open(path, "rb") as fh:
        raw = fh.read()
    lines = raw.decode("utf-8").splitlines(keepends=True)
    return lines


def save(path, lines):
    with open(path, "wb") as fh:
        fh.write("".join(lines).encode("utf-8"))


def split_row(line):
    body = line.rstrip("\r\n")
    ending = line[len(body):]
    cells = [c.strip() for c in body.strip().strip("|").split("|")]
    return cells, ending


def join_row(cells, ending):
    return "| " + " | ".join(cells) + " |" + ending


def rows(lines):
    for i, line in enumerate(lines):
        if ROW_RE.match(line):
            cells, _ = split_row(line)
            if len(cells) >= 7:
                yield i, cells


def find(lines, iid):
    hits = [(i, c) for i, c in rows(lines) if c[0] == iid]
    if not hits:
        raise SystemExit(f"{iid}: not in the ledger (bible IDs only — add the bible entry + ledger row first)")
    if len(hits) > 1:
        raise SystemExit(f"{iid}: {len(hits)} rows — run `ledger.py check` and fix the duplicate")
    return hits[0]


def cmd_get(lines, iid):
    _, c = find(lines, iid)
    for k, v in zip(COLS, c):
        print(f"{k:16} {v}")


def cmd_set(path, lines, iid, status, sprint=None, assetid=None, note=None, force=False, dry=False):
    if status not in VOCAB:
        raise SystemExit(f"status {status!r} not in vocabulary: {', '.join(VOCAB)}")
    i, c = find(lines, iid)
    old = c[3]
    if old != status:
        backwards = old in ORDER and status in ORDER and ORDER.index(status) < ORDER.index(old)
        deferred = "deferred-post-launch" in (old, status)
        if (backwards or deferred) and not force:
            raise SystemExit(f"{iid}: {old} -> {status} needs --force and a --note (backwards or deferred move)")
        if (backwards or deferred) and not note:
            raise SystemExit(f"{iid}: --force moves need a --note saying why")
    if assetid is not None:
        if not str(assetid).isdigit():
            raise SystemExit(f"--assetid must be the numeric Roblox asset id, got {assetid!r}")
        c[5] = str(assetid)
    if status == "uploaded" and not c[5].isdigit():
        raise SystemExit(f"{iid}: 'uploaded' needs --assetid <number>")
    if sprint:
        c[4] = sprint
    c[3] = status
    if note:
        stamp = datetime.date.today().isoformat()
        c[6] = (c[6] + "; " if c[6] else "") + f"{note} ({stamp})"
    _, ending = split_row(lines[i])
    new = join_row(c, ending)
    print(f"- {lines[i].rstrip()}\n+ {new.rstrip()}")
    if dry:
        print("LEDGER dry-run (not written)")
        return
    lines[i] = new
    save(path, lines)
    print(f"LEDGER {iid} {old} -> {status} written")


def cmd_list(lines, status=None, sprint=None, prefix=None):
    n = 0
    for _, c in rows(lines):
        if status and c[3] != status:
            continue
        if sprint and sprint not in [s.strip() for s in c[4].split(";")]:
            continue
        if prefix and not c[0].startswith(prefix):
            continue
        print(f"{c[0]:34} {c[3]:22} {c[4]:18} {c[5]}")
        n += 1
    print(f"LEDGER list: {n} rows")


REG_PREFIXES = ("EN-", "EL-", "BS-", "ENV-", "PRP-", "TWR-", "NPC-", "CH-", "COS-")
REG_ALLOW = set()
MODEL_IDS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "assets", "models", "model_ids.json")


def registered_ids(path=MODEL_IDS):
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as f:
        return set(json.load(f).get("models", {}))


def cmd_check(lines, models=None):
    problems, seen, count = [], {}, 0
    if models is None:
        models = registered_ids()
    for i, c in rows(lines):
        count += 1
        if c[0] in seen:
            problems.append(f"line {i + 1}: duplicate {c[0]} (first at line {seen[c[0]] + 1})")
        seen.setdefault(c[0], i)
        if c[3] not in VOCAB:
            problems.append(f"line {i + 1}: {c[0]} status {c[3]!r} not in vocabulary")
        if not c[4] and c[3] != "deferred-post-launch":
            problems.append(f"line {i + 1}: {c[0]} has no owning sprint")
        if c[3] == "uploaded" and not c[5].isdigit():
            problems.append(f"line {i + 1}: {c[0]} uploaded without a numeric asset id")
        if (models is not None and c[0].startswith(REG_PREFIXES) and c[5].isdigit()
                and c[0] not in models and c[0] not in REG_ALLOW
                and not any(m.startswith(c[0] + "_") for m in models)):
            problems.append(f"line {i + 1}: {c[0]} has Roblox asset id {c[5]} but no assets/models/model_ids.json entry (unregistered model)")
    head = next((re.search(r"Rows: (\d+)", l) for l in lines if "Rows: " in l), None)
    if head and int(head.group(1)) != count:
        problems.append(f"header says Rows: {head.group(1)} but the tables have {count} rows")
    endings = {("crlf" if l.endswith("\r\n") else "lf") for l in lines if l.endswith("\n")}
    for p in problems:
        print("FAIL:", p)
    by = {}
    for _, c in rows(lines):
        by[c[3]] = by.get(c[3], 0) + 1
    print("counts:", ", ".join(f"{k}={v}" for k, v in sorted(by.items())), f"· line endings: {'+'.join(sorted(endings))}")
    print(f"LEDGER CHECK {'PASS' if not problems else 'FAIL'}: {count} rows, {len(problems)} problem(s)")
    return not problems


def selftest():
    import tempfile
    tmp = tempfile.mkdtemp(prefix="ledger_")
    p = os.path.join(tmp, "L.md")
    text = ("# Ledger\r\nRows: 3 · test\r\n\r\n| ID | Category | Batch | Status | Sprint | Roblox Asset ID | Notes |\r\n"
            "|---|---|---|---|---|---|---|\r\n"
            "| SFX-UI-BADGE | SFX | A | not-started | T-01 |  | badge unlocked |\r\n"
            "| EN-SLIME | Enemy | D | concept-approved | T-02 |  | ok |\n"
            "| BDG-FIRST-KILL | Badge | A | not-started | T-01 |  |  |\r\n")
    open(p, "wb").write(text.encode())
    L = load(p)
    results = [("check passes on a good file", cmd_check(L))]
    cmd_set(p, L, "SFX-UI-BADGE", "concept", note="v2 picked")
    after = open(p, "rb").read().decode()
    results.append(("only the target row changed", after.replace("| SFX-UI-BADGE | SFX | A | concept | T-01 |  | badge unlocked; v2 picked (" + datetime.date.today().isoformat() + ") |", "X")
                    == text.replace("| SFX-UI-BADGE | SFX | A | not-started | T-01 |  | badge unlocked |", "X")))
    results.append(("mixed CRLF/LF endings preserved", after.count("\r\n") == text.count("\r\n")))
    for args, label in [((p, load(p), "EN-SLIME", "concept"), "backwards move refused without --force"),
                        ((p, load(p), "EN-SLIME", "uploaded"), "uploaded without assetid refused"),
                        ((p, load(p), "EN-SLIME", "done"), "unknown status refused"),
                        ((p, load(p), "EN-NOPE", "model"), "unknown ID refused")]:
        try:
            cmd_set(*args)
            results.append((label, False))
        except SystemExit:
            results.append((label, True))
    cmd_set(p, load(p), "EN-SLIME", "uploaded", assetid="123456789")
    results.append(("uploaded with assetid written", "| EN-SLIME | Enemy | D | uploaded | T-02 | 123456789 | ok |\n" in open(p, encoding="utf-8", newline="").read()))
    bad = load(p) + ["| EN-SLIME | Enemy | D | model | T-02 |  | dup |\n"]
    results.append(("check catches duplicate + row count", not cmd_check(bad)))
    reg_lines = ["| EN-REG | Enemy | D | uploaded | T-03 | 555 | a |\n"]
    results.append(("registration rule fails an unregistered row", not cmd_check(reg_lines, models={"EN-OTHER"})))
    results.append(("registration rule passes a registered row", cmd_check(reg_lines, models={"EN-REG"})))
    results.append(("registration rule passes a tier-suffixed row", cmd_check(reg_lines, models={"EN-REG_T1"})))
    ok = True
    for n, g in results:
        ok &= g
        print(f"{'PASS' if g else 'FAIL'}: selftest {n}")
    print(f"LEDGER SELFTEST {'PASS' if ok else 'FAIL'} ({tmp})")
    return ok


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("cmd", nargs="?", choices=["get", "set", "list", "check"])
    ap.add_argument("id", nargs="?")
    ap.add_argument("status", nargs="?")
    ap.add_argument("--file", default=DEFAULT)
    ap.add_argument("--sprint")
    ap.add_argument("--assetid")
    ap.add_argument("--note")
    ap.add_argument("--prefix")
    ap.add_argument("--status", dest="status_filter", help="list: only rows with this status")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return 0 if selftest() else 1
    if not a.cmd:
        ap.error("command required")
    lines = load(a.file)
    if a.cmd == "get":
        cmd_get(lines, a.id)
    elif a.cmd == "set":
        if not (a.id and a.status):
            ap.error("set <ID> <status>")
        cmd_set(a.file, lines, a.id, a.status, a.sprint, a.assetid, a.note, a.force, a.dry_run)
    elif a.cmd == "list":
        cmd_list(lines, a.status_filter, a.sprint, a.prefix)
    elif a.cmd == "check":
        return 0 if cmd_check(lines) else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
