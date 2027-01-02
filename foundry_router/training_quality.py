"""The quality signal on captured calls: what the router itself knows about
each request, joined by `request_id`.

  request_log.outcome   ok | error | cancelled | timeout | denied
  response_feedback     thumbs up / down (+1 / -1), summed per request
  perf_samples          ttft, tokens/s, timing source, cache hit
  training_outcomes     labels the coordinator posted after it verified the
                        work: gate_pass, review_approved, vision_approved (or the
                        negative gate_fail, review_changes, vision_changes)
  session_grades        what became of a whole session of a finished sprint (v0.181.421):
                        accepted, repaired, dropped, no_commit or not_known

The join is made when records are read (GET /v1/foundry/capture/records, the
download in the Training tab, the nightly preparation), never written into the
capture store, so a label that arrives after the call still reaches the training
pipeline on the next read. The prepared store keeps each call as it was first
read, so whoever grades from that store also asks `Known` (v0.181.416).
The pipeline turns it into `outcome.router` on an episode (foundry_training.labels)
and the curate policy tokens `router_ok` / `router_verified` test it. Which
model's output may become a training target is still the project's
`allow_frontier_targets`; nothing here changes it.
"""

from __future__ import annotations

import json
import time
from typing import Iterable, Optional

from foundry_training.labels import NEGATIVE_LABELS as NEGATIVE
from foundry_training.labels import POSITIVE_LABELS as POSITIVE
from foundry_training.labels import quality_state

LABELS = POSITIVE + NEGATIVE
GRADES = ("accepted", "repaired", "dropped", "no_commit", "not_known")
MAX_GRADES = 2000                 # sessions in one post (one sprint)
MAX_REQUESTS = 2000
_CHUNK = 400


class OutcomeError(ValueError):
    pass


def _chunks(items: list, n: int = _CHUNK) -> Iterable[list]:
    for i in range(0, len(items), n):
        yield items[i:i + n]


def resolve_requests(db, sel: dict) -> list[str]:
    """request ids a coordinator outcome covers when it names the work instead
    of the requests: project + task (+ session ids / run, + the time the
    verified head was committed) over the calls of the given roles (default the
    implementer: a gate certifies the implementer's output, not the reviewer's)."""
    project, task = str(sel.get("project_id") or ""), str(sel.get("task_id") or "")
    if not (project and task):
        return []
    where = ["project_id=?", "work_task_id=?", "COALESCE(request_id,'') != ''"]
    args: list = [project, task]
    roles = sel.get("roles") or ["implementer"]
    where.append("role IN (%s)" % ",".join("?" * len(roles)))
    args += [str(r) for r in roles]
    sessions = [str(s) for s in (sel.get("session_ids") or []) if s]
    if sessions:
        where.append("session_id IN (%s)" % ",".join("?" * len(sessions)))
        args += sessions
    if sel.get("run_id"):
        where.append("run_id=?")
        args.append(str(sel["run_id"]))
    if sel.get("until_ts"):
        where.append("datetime(ts) <= datetime(?, 'unixepoch')")
        args.append(float(sel["until_ts"]))
    where.append("outcome='ok'")
    rows = db.query("SELECT request_id FROM request_log WHERE " + " AND ".join(where)
                    + " ORDER BY id DESC LIMIT ?", (*args, MAX_REQUESTS))
    return [r["request_id"] for r in rows]


def add_outcomes(db, body: dict, source: str = "") -> dict:
    """Record a coordinator label for request ids (or for the work they came
    from). Idempotent per (request, label)."""
    label = str(body.get("label") or "")
    if label not in LABELS:
        raise OutcomeError(f"label must be one of {', '.join(LABELS)}")
    ids = [str(x) for x in (body.get("request_ids") or []) if x]
    if len(ids) > MAX_REQUESTS:
        raise OutcomeError(f"at most {MAX_REQUESTS} request ids per post")
    resolved = False
    if not ids:
        ids = resolve_requests(db, body)
        resolved = True
    if not ids:
        raise OutcomeError("give request_ids, or project_id + task_id of calls that were recorded")
    ev = body.get("evidence")
    evidence = json.dumps(ev, default=str)[:2000] if ev else ""
    now = time.time()
    n = 0
    project, task = str(body.get("project_id") or ""), str(body.get("task_id") or "")
    if not (project and task):
        # request ids given without the work they belong to: take it from the log
        row = db.query_one("SELECT project_id, work_task_id FROM request_log WHERE request_id=? "
                           "AND COALESCE(project_id,'') != ''", (ids[0],))
        if row:
            project, task = project or row["project_id"], task or row["work_task_id"] or ""
    for rid in ids:
        n += db.execute_count(
            "INSERT OR IGNORE INTO training_outcomes (ts, request_id, label, source, project_id, "
            "task_id, evidence) VALUES (?,?,?,?,?,?,?)",
            (now, rid, label, source[:80], project[:160], task[:160], evidence))
    return {"label": label, "requests": len(ids), "recorded": n, "resolved_from_work": resolved}


def _text(v, n: int) -> str:
    return str(v if v is not None else "")[:n]


def _grade_row(r, project: str, task: str) -> tuple:
    """(session, task, grade, why, detail) of one posted row, checked."""
    if not isinstance(r, dict) or not r.get("session_id"):
        raise OutcomeError("every row needs a session_id")
    if r.get("grade") not in GRADES:
        raise OutcomeError(f"grade must be one of {', '.join(GRADES)}")
    commits = [[_text(x, 64) for x in c[:2]] for c in (r.get("commits") or [])[:40]
               if isinstance(c, (list, tuple))]
    num = lambda v: v if isinstance(v, (int, float)) and not isinstance(v, bool) else None  # noqa: E731
    detail = {"run_id": _text(r.get("run_id"), 120), "phase": _text(r.get("phase"), 40),
              "reason": _text(r.get("reason"), 300),
              "at_once": r["at_once"] if isinstance(r.get("at_once"), bool) else None,
              "repaired_by": _text(r.get("repaired_by"), 160), "commits": commits,
              "made": num(r.get("made")), "in_result": num(r.get("in_result")),
              "started_ts": num(r.get("started_ts")),
              "approved_head": _text(r.get("approved_head"), 64),
              "approved_main": _text(r.get("approved_main"), 64)}
    if r.get("start"):                # v0.181.435: the commit the session began at
        detail["start"] = _text(r["start"], 64)
    return (_text(r["session_id"], 160), _text(task, 160), r["grade"], _text(r.get("why"), 60),
            json.dumps(detail, sort_keys=True))


def add_grades(db, body: dict, source: str = "") -> dict:
    """Take in what became of the sessions of one finished sprint: {project_id, task_id, rows,
    files, files_total, approved_head}. All of it or nothing. A row that says what is known
    already changes nothing; another answer replaces the one before."""
    project, task = _text(body.get("project_id"), 160), _text(body.get("task_id"), 160)
    rows = body.get("rows")
    if not (project and task) or not isinstance(rows, list):
        raise OutcomeError("give project_id, task_id and rows")
    if len(rows) > MAX_GRADES:
        raise OutcomeError(f"at most {MAX_GRADES} sessions per post")
    want = {x[0]: x for x in (_grade_row(r, project, task) for r in rows)}
    have: dict = {}
    for part in _chunks(sorted(want)):
        for r in db.query("SELECT session_id, task_id, grade, why, detail FROM session_grades "
                          "WHERE project_id=? AND session_id IN (%s)" % ",".join("?" * len(part)),
                          (project, *part)):
            have[r["session_id"]] = (r["session_id"], r["task_id"], r["grade"], r["why"], r["detail"])
    new = [x for sid, x in want.items() if have.get(sid) != x]
    now = time.time()
    if new:
        db.executemany("INSERT OR REPLACE INTO session_grades (ts, project_id, session_id, task_id, "
                       "grade, why, detail, source) VALUES (?,?,?,?,?,?,?,?)",
                       [(now, project, *x, source[:80]) for x in new])
    files = body.get("files")
    if isinstance(files, list):
        kept = [_text(f, 400) for f in files[:400]]
        total = body.get("files_total")
        db.execute("INSERT OR REPLACE INTO sprint_files (project_id, task_id, ts, approved_head, "
                   "files, files_total) VALUES (?,?,?,?,?,?)",
                   (project, task, now, _text(body.get("approved_head"), 64), json.dumps(kept),
                    total if isinstance(total, int) else len(files)))
    return {"sessions": len(want), "recorded": len(new)}


def grades_after(db, after_id: int, limit: int, only: Optional[list] = None) -> list[dict]:
    """Grades in the order they were taken in, for a training pipeline on another machine. `only`:
    these projects'."""
    mine = f" AND project_id IN ({','.join('?' * len(only))})" if only else ""
    out = db.query("SELECT id, ts, project_id, session_id, task_id, grade, why, detail FROM "
                   f"session_grades WHERE id > ?{mine} ORDER BY id LIMIT ?", (after_id, *(only or []), limit))
    for r in out:
        r["detail"] = json.loads(r["detail"] or "{}")
    return out


def grade_counts(db) -> dict:
    """{project: {grade: sessions}} for the Training page."""
    out: dict = {}
    for r in db.query("SELECT project_id, grade, COUNT(*) AS n FROM session_grades "
                      "GROUP BY project_id, grade"):
        out.setdefault(r["project_id"], {})[r["grade"]] = r["n"]
    return out


def sprint_files(db, project: str, task: str) -> Optional[dict]:
    r = db.query_one("SELECT files, files_total, approved_head, ts FROM sprint_files WHERE "
                     "project_id=? AND task_id=?", (project, task))
    return {**r, "files": json.loads(r["files"] or "[]")} if r else None


def with_calls(store_dir, project: str, sessions: list) -> Optional[list]:
    """Those of `sessions` whose model calls are in the prepared store; None when there is none."""
    import sqlite3
    import urllib.parse
    from pathlib import Path
    path = Path(store_dir) / "normalized.sqlite"
    if not path.exists():
        return None
    ids = [str(s) for s in sessions if s][:MAX_GRADES]
    c = sqlite3.connect(f"file:{urllib.parse.quote(str(path))}?mode=ro", uri=True, timeout=10)
    try:
        return [r[0] for part in _chunks(ids) for r in c.execute(
            "SELECT DISTINCT session_id FROM events WHERE project_id=? AND deleted=0 AND "
            "event_type='model_call' AND session_id IN (%s)" % ",".join("?" * len(part)),
            (project, *part))]
    finally:
        c.close()


def attach(db, rows: list[dict]) -> list[dict]:
    """Add row["quality"] to capture rows that carry a request id."""
    rids = sorted({r.get("request_id") for r in rows if r.get("request_id")})
    if not rids:
        return rows
    req: dict = {}
    perf: dict = {}
    labels: dict = {}
    fb: dict = {}
    grades: dict = {}
    try:
        for part in _chunks(sorted({r["session_id"] for r in rows if r.get("session_id")})):
            for r in db.query("SELECT project_id, session_id, grade FROM session_grades WHERE "
                              "session_id IN (%s)" % ",".join("?" * len(part)), tuple(part)):
                grades[(r["project_id"], r["session_id"])] = r["grade"]
        for part in _chunks(rids):
            ph = ",".join("?" * len(part))
            for r in db.query(f"SELECT id, request_id, outcome, status, error, duration_ms, "
                              f"est_cost_usd, served_backend FROM request_log "
                              f"WHERE request_id IN ({ph})", tuple(part)):
                req[r["request_id"]] = r
            for r in db.query(f"SELECT request_id, backend, model, ttft_ms, decode_tps, eff_tps, "
                              f"timing_src, cache_hit_pct, wall_ms, completion_tokens "
                              f"FROM perf_samples WHERE request_id IN ({ph}) ORDER BY id",
                              tuple(part)):
                perf.setdefault(r["request_id"], []).append(r)
            for r in db.query(f"SELECT request_id, label, source, ts, evidence FROM "
                              f"training_outcomes WHERE request_id IN ({ph}) ORDER BY id",
                              tuple(part)):
                labels.setdefault(r["request_id"], []).append(
                    {"label": r["label"], "source": r["source"], "ts": r["ts"],
                     "evidence": r["evidence"] or ""})
        log_ids = {v["id"]: k for k, v in req.items()}
        for part in _chunks(sorted(log_ids)):
            ph = ",".join("?" * len(part))
            for r in db.query(f"SELECT request_log_id, SUM(rating) AS score FROM response_feedback "
                              f"WHERE request_log_id IN ({ph}) GROUP BY request_log_id",
                              tuple(part)):
                fb[log_ids[r["request_log_id"]]] = r["score"]
    except Exception:                                   # noqa: BLE001 - quality is best effort
        return rows
    for row in rows:
        rid = row.get("request_id")
        if not rid:
            continue
        rl = req.get(rid) or {}
        mine = perf.get(rid) or []
        p = next((x for x in mine if x["backend"] == row.get("backend")
                  and x["model"] == row.get("model")), mine[0] if mine else None)
        q = {"outcome": rl.get("outcome"), "status": rl.get("status"),
             "feedback": fb.get(rid), "labels": labels.get(rid, []),
             "cost_usd": rl.get("est_cost_usd"), "request_ms": rl.get("duration_ms")}
        if p:
            q["perf"] = {k: p[k] for k in ("ttft_ms", "decode_tps", "eff_tps", "timing_src",
                                           "cache_hit_pct", "wall_ms")}
        grade = grades.get((row.get("project_id") or "", row.get("session_id")))
        if grade:
            q["grade"] = grade
        if rl or p or q["labels"] or grade:
            row["quality"] = q
    return rows


class Known:
    """How a request ended and how it was rated, as the router's records say now.
    `db` answers `.query(sql, args)`. An error is the caller's to see: a rating that
    cannot be read is not the same as no rating."""

    def __init__(self, db):
        self.db = db
        # few requests are rated, so all of them are read at once
        self._ratings = {r["request_id"]: r["score"] for r in db.query(
            "SELECT l.request_id, SUM(f.rating) AS score FROM response_feedback f "
            "JOIN request_log l ON l.id = f.request_log_id "
            "WHERE COALESCE(l.request_id, '') != '' GROUP BY l.request_id")}
        self._grades, self._starts = {}, {}
        for r in db.query("SELECT session_id, grade, detail FROM session_grades ORDER BY id"):
            self._grades[r["session_id"]] = r["grade"]
            try:
                first = json.loads(r["detail"] or "{}").get("start")
            except (ValueError, AttributeError):
                first = None
            if first:
                self._starts[r["session_id"]] = str(first)

    def grade(self, session_id: str) -> str:
        """What became of a session of a finished sprint; "" when it is not one or not graded."""
        return self._grades.get(session_id) or ""

    def start(self, session_id: str) -> dict:
        """Where its checkout stood when it began: {commit, from}, {} when nobody said."""
        sha = self._starts.get(session_id)
        return {"commit": sha, "from": "the coordinator"} if sha else {}

    def rating(self, request_id: str) -> Optional[int]:
        """The sum of its thumbs, None when nobody rated it."""
        return self._ratings.get(request_id)

    def outcome(self, request_id: str) -> Optional[str]:
        rows = self.db.query("SELECT outcome FROM request_log WHERE request_id=? "
                             "ORDER BY id DESC LIMIT 1", (request_id,))
        return rows[0]["outcome"] if rows else None


def chatml_example(call: dict) -> Optional[dict]:
    """One captured, successful backend call as a {"messages", "tools"} line
    (the chatml-tools shape): the effective prompt plus the reply as the final
    assistant turn. Reasoning is left out, as in every training export."""
    body = call.get("body") or {}
    resp = body.get("response") or {}
    if call.get("kind") != "backend_call" or call.get("status") != "ok":
        return None
    if not (resp.get("content") or resp.get("tool_calls")):
        return None
    req = body.get("request") or {}
    msgs = [m for m in req.get("messages") or [] if isinstance(m, dict)]
    final: dict = {"role": "assistant", "content": resp.get("content") or ""}
    if resp.get("tool_calls"):
        final["tool_calls"] = [{"id": t.get("id"), "type": "function", "function": {
            "name": t.get("name"), "arguments": t.get("arguments") if isinstance(
                t.get("arguments"), str) else json.dumps(t.get("arguments") or {})}}
            for t in resp["tool_calls"]]
    out = {"messages": msgs + [final]}
    if req.get("tools"):
        out["tools"] = req["tools"]
    return out


def passes(call: dict, need: str) -> bool:
    """Does a captured row satisfy a download filter: "" (everything), "ok"
    (router_ok: the call succeeded, no thumbs-down, no negative label), "verified"
    (router_ok plus a positive coordinator label) or "accepted" (router_ok, and verified or of
    a session whose work is in an approved sprint)."""
    if not need:
        return True
    st = quality_state(call.get("quality"))
    if not st["ok"] or need == "ok":
        return bool(st["ok"])
    return bool(st["positive"] or (need == "accepted" and
                                   (call.get("quality") or {}).get("grade") == "accepted"))
