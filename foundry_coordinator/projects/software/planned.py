"""Sprints that are only planned, held against the same rules as real ones (v0.181.434).

`check` asks the project's adapter about sprints that stand in no file yet: the adapter reads the files
from memory instead of the repository. It writes nothing.
"""

from __future__ import annotations

import os
from typing import Optional

from foundry_automation import talk_plan as TP

from ...adapters import git as G
from ...adapters.project import AdapterError, _parse_task_file
from . import judges as J
from .adapter import SoftwareAdapter, Tree, plan_of


class PlannedTree(Tree):
    """The files of a commit (`under`; none for a project that is not there yet) with others on top."""

    def __init__(self, more: dict, under: Optional[Tree] = None):
        self.ws, self.rev = (under.ws, under.rev) if under else (None, "")
        self.links = dict(under.links) if under else {}
        self.files = dict(under.files) if under else {}
        self.more = dict(more)
        for path in more:
            self.files[path] = self.files[J.plain(path)] = path

    def text(self, path: str) -> str:
        p = self.find(path)
        return self.more[p] if p in self.more else super().text(path)


class _Planned(SoftwareAdapter):
    def __init__(self, profile, state_dir: str, tree: PlannedTree):
        super().__init__(profile, state_dir)
        self.tree = tree

    def _now(self) -> Tree:
        return self.tree

    def _allowed(self, spec) -> set:
        return plan_of(spec)                 # the card names them, and the yes to it is the approval


def check(profile, state_dir: str, tree: PlannedTree, made: list, known=()) -> list:
    """What is wrong with these sprints, in words ([] = nothing). `known`: ids a sprint may wait for
    beside those in the task file."""
    root = os.path.normcase(os.path.abspath(profile.workspace))
    hooks = G.HOOKS_OFF.get(root)
    adapter, out = _Planned(profile, state_dir, tree), []
    if hooks is None:                        # the real adapter's word on this folder stays
        G.HOOKS_OFF.pop(root, None)
    else:
        G.HOOKS_OFF[root] = hooks
    try:
        items = _parse_task_file(TP.TASK_FILE, tree.text(TP.TASK_FILE))
    except AdapterError as e:
        return [str(e)]
    ids = {str(t.get("id")) for t in items if isinstance(t, dict)} | set(known)
    for m in made:
        try:
            spec = adapter._spec_from_items(m["id"], items, tree.text)
            why = adapter.preflight_task(spec)
        except AdapterError as e:
            why = str(e)
        else:
            if not why and (spec.scope != m["entry"]["scope"] or not spec.spec.strip()):
                why = "its entry does not read back as it was written"
            lost = [d for d in spec.deps if d not in ids]
            if not why and lost:
                why = f"it waits for {', '.join(lost)}, which the project does not have"
        if why:
            out.append(f"{m['id']}: {why}")
    return out
