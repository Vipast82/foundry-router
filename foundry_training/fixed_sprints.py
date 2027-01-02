"""The sprints whose work is a fixed test task (the coordinator's fixed_tasks.py, v0.181.434).

A model trained on a sprint cannot be tested with it any more, so every export leaves these out. The
store remembers them per project: on the coordinator's own machine from its database, on the router
from the coordinator's heartbeat (training_prep.py). A project nobody spoke of keeps what it had."""

from __future__ import annotations

import json

KEY = "test-sprints:"
# a try of such a task: its work's name, its session's title, its folder and the one commit in it begin so
MARK = "FIXED-TASK-"


def is_try(*said) -> bool:
    """Does one of these (a task, a title, a folder, a commit's message) belong to a try? Then it is no
    training data."""
    return any(MARK in str(x) for x in said if x)


def keep(store, names: dict) -> None:
    for pid, tasks in (names or {}).items():
        if isinstance(tasks, (list, tuple, set, frozenset)):
            said = json.dumps(sorted({str(t) for t in tasks}))
            if said != (store.checkpoint(KEY + str(pid)) or "[]"):
                store.set_checkpoint(KEY + str(pid), said)


def of(store, project: str) -> frozenset:
    try:
        return frozenset(json.loads(store.checkpoint(KEY + project) or "[]"))
    except ValueError:
        return frozenset()


def groups(store, projects) -> set:
    """The same, as the episodes name their group."""
    return {f"{p}:{t}" for p in projects for t in of(store, p)}


def from_coordinator(db: str) -> dict:
    """{project: sprints} of a coordinator's database."""
    import sqlite3

    from foundry_coordinator.fixed_tasks import sprints
    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    try:
        def q(sql, args=()):
            return [dict(r) for r in c.execute(sql, args)]
        return {r["project_id"]: sprints(q, r["project_id"]) for r in q("SELECT DISTINCT project_id FROM tasks")}
    finally:
        c.close()
