"""How often past releases touched a guarded file or tripped a guard on tests.

A paper count over the release tags of the repository, newest first: for each release and the
one before it, the guarded files that differ (protected.py) and what the guards on tests say
(guards.py): how often does a release hold something to look at?
"""
from __future__ import annotations

from . import git, guards, protected


def over(repo: str, last: int = 50) -> dict:
    tags = git.release_tags(repo)
    pairs = list(zip(tags[:-1], tags[1:]))[-max(1, int(last)):]
    rows = []
    for old, new in reversed(pairs):
        try:
            a, b = git.tree(repo, old), git.tree(repo, new)
            rep = protected.report(repo, old, new)
            hits = guards.hits(repo, old, new, a, b)
        except Exception as e:                                    # noqa: BLE001 (one release, not the count)
            rows.append({"release": new, "before": old, "error": f"{type(e).__name__}: {e}"[:200]})
            continue
        rows.append({"release": new, "before": old, "files": rep["changed_in_all"],
                     "guarded": len(rep["files"]), "asks": rep["asks"], "by_group": rep["by_group"],
                     "guard_hits": len(hits),
                     "paths": [f["path"] for f in rep["files"] if set(f["groups"]) & set(protected.ASKS)]})
    good = [r for r in rows if "error" not in r]
    often: dict = {}
    for r in good:
        for p in r["paths"]:
            often[p] = often.get(p, 0) + 1
    return {"releases": len(rows), "read": len(good),
            "with_a_guarded_change": sum(1 for r in good if r["asks"]),
            "with_a_guard_hit": sum(1 for r in good if r["guard_hits"]),
            "by_group": {g: sum(1 for r in good if r["by_group"].get(g)) for g, _, _ in protected.GROUPS},
            "most_touched": sorted(often.items(), key=lambda kv: (-kv[1], kv[0]))[:15],
            "rows": rows}


def text(rep: dict) -> str:
    n = rep["read"]
    out = [f"The last {rep['releases']} releases ({n} could be read):",
           f"  {rep['with_a_guarded_change']} of {n} changed a guarded file that would be the owner's to see",
           f"  {rep['with_a_guard_hit']} of {n} tripped a guard on tests", "", "  By group (releases that touched it):"]
    out += [f"    {protected.LABEL[g]}: {k} of {n}" for g, k in rep["by_group"].items()]
    out += ["", "  Guarded files touched most often:"]
    out += [f"    {k:3}  {p}" for p, k in rep["most_touched"]] or ["    none"]
    out += ["", "  release      files  guarded  to see  guard hits"]
    for r in rep["rows"]:
        out.append(f"  {r['release']:12} could not be read: {r['error']}" if "error" in r else
                   f"  {r['release']:12} {r['files']:5}  {r['guarded']:7}  {r['asks']:6}  {r['guard_hits']:10}")
    return "\n".join(out)
