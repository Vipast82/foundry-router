"""Approved lessons whose range fits the name of no sprint now in work or waiting (v0.181.428), each
with a proposal, for the Memory page's list "Notes to look at". Only names are compared: at work a
lesson's range is looked for in the request's text, so a listed one may still be given. Reads only; a
lesson is changed on the Training page, by a click."""

from __future__ import annotations

from . import lessons as L

ENDED = ("COMPLETE", "CANCELLED")
MOST = 100


def _wider(scope: str, tasks: list) -> str:
    """A wider range that some of `tasks` is in, "" when there is none: a sprint's name becomes its
    kind of work, and that the kind above it (AB-C09 -> AB-C* -> AB*)."""
    pats = [p.strip() for p in scope.split(",") if p.strip()]
    for cut in (lambda p: L._family(p.rstrip("*")), lambda p: L._family(p.rstrip("*")).split("-")[0]):
        new = ",".join(sorted({cut(p) + "*" for p in pats if cut(p)}))
        if new and new != scope and any(L.in_scope(new, t) for t in tasks):
            return new
    return ""


def unmatched(db) -> dict:
    """{"lessons": [{"id", "rule", "scope", "wider", "proposal"}], "total", "sprints"}."""
    tasks = [r["task_id"] for r in db.query(
        f"SELECT task_id FROM cc_tasks WHERE state NOT IN ({','.join('?' * len(ENDED))})", ENDED)]
    out = []
    for r in L.lessons(db, "active", 2000):
        scope = str(r.get("scope") or "").strip()
        if not scope or any(L.in_scope(scope, t) for t in tasks):
            continue
        wider = _wider(scope, tasks)
        out.append({"id": r["id"], "rule": str(r.get("rule") or r.get("text") or "")[:300], "scope": scope[:200],
                    "wider": wider, "proposal": f"widen its range to {wider}" if wider else
                    "retire it, or clear its range so that it holds for every sprint"})
    return {"lessons": out[:MOST], "total": len(out), "sprints": len(tasks)}
