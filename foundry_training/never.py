"""Test tasks stay out of every dataset, also where no sprint is named (v0.181.435).

The sprints the fixed test tasks were cut from are kept in the store (fixed_sprints.py), and a sprint's
own sessions are left out by that. A Claude Code session belongs to no sprint, but it can hold a test
task's text or its answer. So out of a dataset stay

  * a part of a conversation with the mark of a try anywhere in it, whoever captured it
  * a whole session of Claude Code with all its helpers' sessions, when anything in them has that mark or
    names one of the test sprints: a part after a compaction, or a helper, can hold the answer and no
    longer the name. A name that has a number in it counts in any spelling (s-7, S-7_plan.md); one without
    only as it is written

It stays in the store. KEY and MARK are fixed_sprints.py's; a test holds them against each other."""

from __future__ import annotations

import json
import re
from typing import Iterator

KEY = "test-sprints:"
MARK = "FIXED-TASK-"


def sprints(store) -> set:
    """The test sprints of every project of this store."""
    out: set = set()
    for r in store.norm.q("SELECT cursor FROM checkpoints WHERE source_key LIKE ?", (KEY + "%",)):
        try:
            out |= {str(t) for t in json.loads(r["cursor"] or "[]") if str(t).strip()}
        except (ValueError, TypeError):
            raise ValueError("the list of the fixed test tasks' sprints cannot be read, and no dataset is made "
                             "without it. The coordinator's next report writes it anew") from None
    return out


def _names(names: list):
    """One pattern for all of them; a letter or a number beside a name makes it another one."""
    if not names:
        return None
    one = "|".join(f"(?i:{re.escape(n)})" if any(c.isdigit() for c in n) else re.escape(n) for n in names)
    return re.compile(rf"(?<![^\W_])(?:{one})(?![^\W_])")


def _strings(x) -> Iterator[str]:
    """Every text in it, one by one; what a tool call was given may be JSON inside a text."""
    if isinstance(x, str):
        yield x
        if x[:1] in "{[" and x:
            try:
                yield from _strings(json.loads(x))
            except (ValueError, RecursionError):
                pass
    elif isinstance(x, dict):
        for k, v in x.items():
            yield str(k)
            yield from _strings(v)
    elif isinstance(x, (list, tuple)):
        for v in x:
            yield from _strings(v)


def _texts(messages: list) -> Iterator[str]:
    for m in messages:
        for k in ("content", "reasoning"):
            yield from _strings(m.get(k))
        for c in m.get("tool_calls") or ():
            yield from _strings(c)


class Test:
    """`why(messages, source)`: why this conversation is in no dataset, or ""."""
    __test__ = False                  # (no test class, whatever pytest thinks of the name)

    def __init__(self, store):
        self.names = _names(sorted(sprints(store), key=len, reverse=True))

    def families(self, store, tick=None) -> dict:
        """{session of Claude Code: why it is in no dataset}, over the whole store: what is found in one
        session counts for the one that started it and for every helper of that one."""
        parent, found = {}, {}
        for s in store.norm.q("SELECT DISTINCT session_id AS sid FROM events WHERE source_adapter='claude_code' "
                              "AND event_type='model_call' AND deleted=0 AND session_id IS NOT NULL"):
            sid = s["sid"]
            parent.setdefault(sid, "")
            for r in store.norm.q("SELECT parent_session_id, facts FROM events WHERE session_id=? AND deleted=0 "
                                  "AND source_adapter='claude_code' AND event_type='model_call'", (sid,)):
                parent[sid] = r["parent_session_id"] or parent[sid]
                if sid not in found:
                    f = store.unpack(json.loads(r["facts"] or "{}"))
                    said = [m for m in f.get("messages") or () if isinstance(m, dict)]
                    if why := self.why([*said, f], "claude_code"):
                        found[sid] = why
            if tick is not None:
                tick()

        def first(sid: str) -> str:
            been: set = set()
            while parent.get(sid) and sid not in been:
                been.add(sid)
                sid = parent[sid]
            return sid
        whole: dict = {}
        for sid, why in found.items():
            whole.setdefault(first(sid), why)
        return {sid: whole[top] for sid in parent if (top := first(sid)) in whole}

    def why(self, messages: list, source: str = "") -> str:
        named = self.names if source == "claude_code" else None
        for t in _texts(messages):
            if MARK in t:
                return "test_task"
            if named is not None and named.search(t):
                return "test_sprint"
        return ""
