"""What is checked by hand before a release is pushed, as one read-only command.

    the base is an ancestor of the new version (a fast-forward)
    the three version places agree and the version is newer than the base's
    the release notes have exactly one new entry, at the top, for that version, with its
      `Tests:`, `Independent review:` and `Gate:` paragraphs, each ending with the version
    which guarded files differ (protected.py)                       reported, never a failure
    what the two guards on tests say (guards.py)                    reported, never a failure

A failure is a fact about the two commits. The report does not say whether to release.
"""
from __future__ import annotations

import re

from . import git, guards, protected

VERSION_PLACES = protected.VERSION_PLACES
NOTES = "docs/RELEASE_NOTES.md"
ENTRY = re.compile(r"^## v(\d+\.\d+\.\d+) - (.+)$", re.M)
PARAGRAPHS = ("Tests:", "Independent review:", "Gate:")
PLACEHOLDER = re.compile(r"\b(?:TESTS|REVIEW|GATE)_LINE\b")


def versions(repo: str, at: str) -> dict:
    """{place: version or ""} at a commit."""
    out = {}
    for path, pat in VERSION_PLACES:
        m = pat.search(git.show(repo, at, path) or "")
        out[path] = m.group(1) if m else ""
    return out


def entries(text: str) -> list:
    """[(version, title, body)] of the notes, top first."""
    marks = list(ENTRY.finditer(text or ""))
    return [(m.group(1), m.group(2).strip(), text[m.end():(marks[i + 1].start() if i + 1 < len(marks)
                                                         else len(text))])
            for i, m in enumerate(marks)]


def closing(body: str) -> list:
    """The entry's closing paragraphs. Each begins on a line of its own with its name and runs to
    the next of them or to an empty line; they may stand directly under each other."""
    out: list = []
    inside = False
    for line in body.splitlines():
        if line.startswith(PARAGRAPHS):
            out.append(line.strip())
            inside = True
        elif not line.strip():
            inside = False
        elif inside:
            out[-1] += "\n" + line.rstrip()
    return out


def check(repo: str, base: str, head: str) -> dict:
    """{"ok", "checks": [{name, ok, detail}], "version", "guarded": report, "guard_hits": [..]}."""
    rows = []

    def add(name, ok, detail):
        rows.append({"name": name, "ok": bool(ok), "detail": detail})
    b, h = git.commit(repo, base), git.commit(repo, head)
    ff = b != h and git.is_ancestor(repo, b, h)
    add("fast_forward", ff, f"{b[:12]} is an ancestor of {h[:12]}" if ff else
        "the base and the new version are the same commit" if b == h else
        f"{b[:12]} is not an ancestor of {h[:12]}")
    was, now = versions(repo, b), versions(repo, h)
    got = sorted(set(now.values()))
    agree = len(got) == 1 and got[0] != ""
    add("versions_agree", agree, f"all three say {got[0]}" if agree else
        "; ".join(f"{p}: {v or 'not found'}" for p, v in now.items()))
    ver = got[0] if agree else ""
    old = max((v for v in was.values() if v), key=git.version, default="")
    newer = bool(ver) and git.version(ver) > git.version(old or "0.0.0")
    add("version_newer", newer, f"{ver} follows {old or 'no version'}" if newer else
        "not looked at: the version places do not agree" if not agree else
        f"{ver} does not follow {old or 'no version'}")
    notes_was, notes_now = git.show(repo, b, NOTES) or "", git.show(repo, h, NOTES) or ""
    before, after = entries(notes_was), entries(notes_now)
    known = {v for v, _, _ in before}
    new = [e for e in after if e[0] not in known]
    one = len(new) == 1 and bool(after) and after[0][0] == new[0][0]
    add("one_new_entry", one, f"one new entry, at the top: v{new[0][0]} - {new[0][1]}" if one else
        f"{len(new)} new entries" + ("" if not new else ": " + ", ".join("v" + e[0] for e in new[:6]))
        + ("" if not new or (after and after[0][0] == new[0][0]) else "; the new one is not at the top"))
    kept = [e[0] for e in after if e[0] in known] == [e[0] for e in before]
    same = kept and all(a2 == b2 for a2, b2 in zip([e for e in after if e[0] in known], before))
    top = lambda t: t[:m.start()] if (m := ENTRY.search(t)) else t       # noqa: E731
    top_same = top(notes_was) == top(notes_now)
    add("old_entries_untouched", same and top_same,
        "the earlier entries, and the text above them, are as they were" if same and top_same else
        "the text above the entries was changed" if same else
        "an earlier entry was changed, moved or removed")
    if one:
        v, _, body = new[0]
        add("entry_is_this_version", v == ver, f"the entry is v{v}" + (
            "" if v == ver else ", and the version places do not agree" if not agree else
            f", the version places say {ver}"))
        paras = closing(body)
        for name in PARAGRAPHS:
            mine = [p for p in paras if p.startswith(name)]
            good = len(mine) == 1 and mine[0].split()[-1] == "v" + v and not PLACEHOLDER.search(mine[0])
            add("notes_" + name.rstrip(":").lower().replace(" ", "_"), good,
                f"one `{name}` paragraph that ends with v{v}" if good else
                f"no `{name}` paragraph" if not mine else
                f"{len(mine)} `{name}` paragraphs" if len(mine) > 1 else
                f"the `{name}` paragraph is not filled in" if PLACEHOLDER.search(mine[0]) else
                f"the `{name}` paragraph does not end with v{v}")
    guarded = protected.report(repo, b, h)
    hits = guards.hits(repo, b, h, git.tree(repo, b), git.tree(repo, h))
    return {"ok": all(r["ok"] for r in rows), "base": b, "head": h, "version": ver, "checks": rows,
            "guarded": guarded, "guard_hits": hits}


def text(rep: dict) -> str:
    bad = [r for r in rep["checks"] if not r["ok"]]
    out = [f"Release check {rep['base'][:12]} -> {rep['head'][:12]}"
           + (f" (v{rep['version']})" if rep["version"] else "") + ": "
           + ("every check holds." if not bad else f"{len(bad)} of {len(rep['checks'])} checks do not hold.")]
    out += [f"  FAIL  {r['name']}: {r['detail']}" for r in bad]
    out += [f"  ok    {r['name']}: {r['detail']}" for r in rep["checks"] if r["ok"]]
    out += ["", "For the owner to read; not part of the checks above:", "",
            protected.text(rep["guarded"]), ""]
    out.append(f"The guards on tests say {len(rep['guard_hits'])} thing(s)"
               + (" (each says a change may weaken what is asked, not that it does):"
                  if rep["guard_hits"] else "."))
    out += [f"  {h}" for h in rep["guard_hits"][:60]]
    if len(rep["guard_hits"]) > 60:
        out.append(f"  ... and {len(rep['guard_hits']) - 60} more")
    return "\n".join(out)
