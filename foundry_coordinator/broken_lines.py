"""Would the tests notice a wrong line? ([automation] broken_lines, v0.181.374).

A green suite says the code passes the tests, not that the tests would see a mistake. After a sprint
is done, some of the lines it changed are broken on purpose in a scratch copy (`==` for `~=`, `<` for
`>=`, a number one higher), and the project's fast tests run on each. A break no test notices is a line
that could be wrong unseen.

Only a measure: no sprint waits for it, none is sent back. It runs one sprint at a time and only while
no check of a sprint runs. The breaking itself is the adapter's (`try_broken_lines`)."""

from __future__ import annotations

import os
import shutil

from . import model_calls as MC

SETTING = "broken_lines"                         # lines per finished sprint; 0 = off
MOST = 10
NOTHING = "it changed no line"                   # how the reason starts when there was nothing to break
EVERY_S = 120
SHOWN = 20
KEY = ("broken_lines",)                          # one for the whole coordinator: it uses the processor

SCHEMA = """CREATE TABLE IF NOT EXISTS broken_lines (
  project_id TEXT, task_id TEXT, n INTEGER, path TEXT, line INTEGER, was TEXT, now TEXT, outcome TEXT,
  why TEXT, ts REAL, PRIMARY KEY (project_id, task_id, n))"""


def count(P) -> int:
    from .automation import get
    try:
        return min(MOST, int(get(P, SETTING) or 0))
    except (KeyError, TypeError, ValueError):
        return 0


def migrate(store) -> None:
    if not getattr(store, "_broken_ready", False):
        store.x(SCHEMA)
        store._broken_ready = True


def due(store, P, since: float):
    """The newest sprint that finished since the switch went on and was not tried yet."""
    rows = store.q("SELECT t.task_id, t.base_sha, t.head_sha FROM tasks t JOIN (SELECT task_id, MAX(ts) AS ts "
                   "FROM transitions WHERE project_id=? AND to_state='COMPLETE' GROUP BY task_id) d "
                   "ON d.task_id=t.task_id WHERE t.project_id=? AND t.state='COMPLETE' AND d.ts>=? AND "
                   "NOT EXISTS (SELECT 1 FROM broken_lines b WHERE b.project_id=t.project_id AND "
                   "b.task_id=t.task_id) ORDER BY d.ts DESC LIMIT 1", (P.id, P.id, since))
    return rows[0] if rows else None


def tick(c, P) -> None:
    fn, n = getattr(P.adapter, "try_broken_lines", None), count(P)
    mine = c.__dict__.get("_broken_lines")
    if mine:                                     # whoever ticks collects it: its own project may be
        return _take(c, mine, None)              # switched off or on standby by now
    if not c.__dict__.setdefault("_broken_lines_swept", False) and fn is not None:
        c.__dict__["_broken_lines_swept"] = True
        shutil.rmtree(os.path.join(str(getattr(P.adapter, "state_dir", "") or c.state_dir), "broken-lines"),
                      ignore_errors=True)        # the copy of a run that a restart ended
    since = c.store.meta(f"broken_lines_since:{P.id}")
    if not n or fn is None:
        if since:                                # off and on again starts afresh, with no backlog
            c.store.set_meta(f"broken_lines_since:{P.id}", "")
        return
    if not since:
        since = str(c.clock())
        c.store.set_meta(f"broken_lines_since:{P.id}", since)
    at = c.__dict__.setdefault("_broken_lines_at", {})
    if c.clock() - at.get(P.id, -EVERY_S) < EVERY_S or c.bg_checks.running():
        return
    at[P.id] = c.clock()
    migrate(c.store)
    t = due(c.store, P, float(since))
    if t is None:
        return
    tid, base, head, ws = t["task_id"], str(t["base_sha"] or ""), str(t["head_sha"] or ""), P.ws

    def work():
        from .quality import _own_files
        if not base or not head or base == head:
            return {"rows": [], "why": NOTHING + ": it has no commits"}
        return fn(base, head, _own_files(ws, base, head, tid), n)
    c.__dict__["_broken_lines"] = (P.id, tid)
    _take(c, (P.id, tid), work)


def _take(c, mine: tuple, work) -> None:
    """The result, once it is there (`work` starts it; None: it runs already)."""
    calls = MC.of(c)
    try:
        got = calls.get((*KEY, *mine), work, wait_s=0)
    except MC.Pending:
        return
    except Exception as e:                       # noqa: BLE001 (this sprint is not tried again)
        got = {"rows": [], "why": f"{type(e).__name__}: {e}"[:300]}
    calls.done((*KEY, *mine))
    c.__dict__["_broken_lines"] = None
    rows = got["rows"] or [{"path": "", "line": 0, "was": "", "now": "", "outcome": ""}]
    now = c.clock()
    with c.store.tx():
        for i, r in enumerate(rows):
            c.store.x("INSERT OR REPLACE INTO broken_lines (project_id, task_id, n, path, line, was, now, "
                      "outcome, why, ts) VALUES (?,?,?,?,?,?,?,?,?,?)",
                      (*mine, i, r["path"], r["line"], r["was"], r["now"], r["outcome"], got["why"], now))


def measure(store, P, tasks):
    """The Quality page's row: of the lines broken in these sprints, how many a test noticed."""
    migrate(store)
    rows = store.q("SELECT outcome, COUNT(*) AS n FROM broken_lines WHERE project_id=? AND task_id IN ("
                   + ",".join("?" * len(tasks)) + ") GROUP BY outcome", (P.id, *tasks))
    by = {r["outcome"]: int(r["n"]) for r in rows}
    of = by.get("noticed", 0) + by.get("missed", 0)
    if not by:
        return None
    none = store.q("SELECT why FROM broken_lines WHERE project_id=? AND outcome='' AND why NOT LIKE ? AND task_id IN ("
                   + ",".join("?" * len(tasks)) + ") ORDER BY ts DESC", (P.id, NOTHING + "%", *tasks))
    return {"key": "broken_lines", "label": "Lines broken on purpose that a fast test noticed", "unit": "%",
            "better": "higher", "value": round(100.0 * by.get("noticed", 0) / of, 1) if of else None, "of": of,
            "parts": [{"label": "noticed", "n": by.get("noticed", 0)}, {"label": "not noticed", "n": by.get("missed", 0)},
                      {"label": "changed files no fast test reads", "n": by.get("unread", 0)},
                      {"label": "never ended with the broken line", "n": by.get("hang", 0)},
                      {"label": "sprints with nothing to break", "n": by.get("", 0) - len(none)},
                      {"label": "sprints it could not be tried on"
                       + (f" (the last: {none[0]['why'][:120]})" if none else ""), "n": len(none)}]}


def missed(store, P) -> list:
    """The newest breaks no test noticed, for the Quality page."""
    migrate(store)
    return [dict(r) for r in store.q(
        "SELECT task_id AS task, path, line, was, now, ts FROM broken_lines WHERE project_id=? AND "
        "outcome='missed' ORDER BY ts DESC, n LIMIT ?", (P.id, SHOWN))]


__all__ = ["SETTING", "count", "due", "measure", "migrate", "missed", "tick"]
