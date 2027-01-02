"""What really happened in a game's sprints, and the numbers of the Quality page.

Two records, kept from the moment `[automation] quality_records` is on (and 30 days back):

- session_facts: one row per ended session: the models that really served it (the router's
  ledger, not the persona's name), its calls and every token kind.
- finding_facts: one row per finding of a code review, and what became of it: the code changed
  and the next review did not ask again, the next review asked again, only documents changed, or
  the finding was dropped with nothing changed.

Nothing here decides anything: the records and measures only say what happened. The reads that
take time (the router, git) run on a thread (model_calls); the store stays with the tick.
"""

from __future__ import annotations

import json
import re
import time
from typing import Optional

from . import model_calls as MC
from .adapters.base import sum_tokens

SWEEP_EVERY_S = 300
TESTERS_EVERY_S = 60
REPLAY_EVERY_S = 20                      # the replay set's part of the page
SHOW_EVERY_S = 600                       # the measures are counted again this often
BACK_DAYS = 30
SESSIONS_A_SWEEP = 20
FINDINGS_A_SWEEP = 6                     # reviews whose findings are settled per sweep (git)
TRIES = 6                                # a session the router says nothing about: then unknown
LOST_TRIES, LOST_AGAIN_S = 4, 6 * 3600   # commits git cannot read (a slot's, not here yet)
WINDOWS = (("recent", 25), ("before", 25))    # sprints, newest first
KINDS = ("input", "output", "reasoning", "cache_read", "cache_write")

SCHEMA = """
CREATE TABLE IF NOT EXISTS session_facts (
  session_id TEXT PRIMARY KEY, project_id TEXT, task_id TEXT, role TEXT, phase TEXT, persona TEXT,
  ended_ts REAL, outcome TEXT, known INTEGER, models TEXT, backends TEXT, calls INTEGER,
  errors INTEGER, tokens TEXT, tries INTEGER DEFAULT 0, ts REAL);
CREATE INDEX IF NOT EXISTS idx_sfacts_task ON session_facts(project_id, task_id);
CREATE TABLE IF NOT EXISTS finding_facts (
  review_id TEXT, n INTEGER, project_id TEXT, task_id TEXT, role TEXT, severity TEXT, file TEXT,
  text TEXT, reviewed_sha TEXT, next_review TEXT, next_sha TEXT, outcome TEXT, review_ts REAL,
  ts REAL, PRIMARY KEY (review_id, n));
CREATE INDEX IF NOT EXISTS idx_ffacts_task ON finding_facts(project_id, task_id);
CREATE INDEX IF NOT EXISTS idx_reviews_task ON reviews(project_id, task_id, valid, verdict, ts);
CREATE INDEX IF NOT EXISTS idx_sessions_task ON sessions(project_id, task_id);
CREATE INDEX IF NOT EXISTS idx_sessions_ended ON sessions(project_id, ended_ts);
CREATE INDEX IF NOT EXISTS idx_events_kind ON events(project_id, kind);
"""

# what became of a finding, in the page's words
OUTCOMES = {
    "fixed": "the code changed and the next review did not ask again",
    "again": "the next review asked for it again",
    "paper": "only documents, logs or evidence changed, and the next review did not ask again",
    "dropped": "nothing changed, and the next review did not ask again",
    "unchecked": "the sprint ended without another review",
}


def on(P) -> bool:
    return bool(((getattr(P.profile, "automation", None) or {}).get("quality_records")))


def _mem(c) -> dict:
    """What this coordinator remembers between ticks: when it swept, the block it showed."""
    return c.__dict__.setdefault("_quality", {})


def migrate(store) -> None:
    if getattr(store, "_quality_ready", False):
        return
    for stmt in SCHEMA.split(";"):
        if stmt.strip():
            store.x(stmt)
    store._quality_ready = True


def note_review_call(c, P, t: dict, prep: dict, meta: Optional[dict]) -> None:
    """A code review is one direct call without an agent session: its row is written when the
    answer is in, from the answer's own headers and usage."""
    if not on(P):
        return
    migrate(c.store)
    meta = meta or {}
    use = meta.get("usage") if isinstance(meta.get("usage"), dict) else {}
    part = lambda k, n: int(((use.get(k) or {}).get(n) if isinstance(use.get(k), dict) else 0) or 0)  # noqa: E731
    read, think = part("prompt_tokens_details", "cached_tokens"), part("completion_tokens_details", "reasoning_tokens")
    toks = {"input": max(0, int(use.get("prompt_tokens") or 0) - read), "cache_read": read,
            "output": max(0, int(use.get("completion_tokens") or 0) - think), "reasoning": think} if use else {}
    model, now = str(meta.get("served_model") or ""), c.clock()
    c.store.x("INSERT OR REPLACE INTO session_facts (session_id, project_id, task_id, role, phase, persona, "
              "ended_ts, outcome, known, models, backends, calls, errors, tokens, tries, ts) VALUES "
              "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
              (prep["rsid"], P.id, t["task_id"], prep["role"], "review", prep["persona"], now, "done",
               int(bool(model)), json.dumps([model] if model else []),
               json.dumps([meta["served_backend"]] if meta.get("served_backend") else []), 1, 0,
               json.dumps({k: v for k, v in toks.items() if v}), TRIES, now))


def paper(path: str) -> bool:
    """A document, a log, a picture: not something the game runs or a test checks."""
    p = str(path or "").replace("\\", "/").lower()
    if p.startswith(("src/", "tests/")):
        return False
    return p.startswith(("docs/", ".plan/")) or p.endswith((".md", ".log", ".txt", ".png", ".jpg", ".jpeg", ".webp"))


def _since(store, P) -> float:
    key = f"quality_since:{P.id}"
    v = store.meta(key)
    if not v:
        v = str(time.time() - BACK_DAYS * 86400)
        store.set_meta(key, v)
    return float(v)


# ------------------------------------------------------------------ the sweep

def sweep(c, P) -> int:
    """One small step, at most every SWEEP_EVERY_S. Returns the rows written."""
    if not on(P):
        return 0
    calls, key = MC.of(c), ("quality", P.id)
    if not calls.started(key):
        now, mem = c.clock(), _mem(c)
        if now - mem.get(("sweep", P.id), -SWEEP_EVERY_S) < SWEEP_EVERY_S:
            return 0
        mem[("sweep", P.id)] = now
        migrate(c.store)
        since = _since(c.store, P)
        sess = _sessions_due(c.store, P, since)
        revs = _reviews_due(c.store, P, since, _lost(c.store, P), now)
        if not sess and not revs:
            return 0
        served = getattr(P.foundry, "served_models", None) if P.foundry is not None else None
        client, ws = P.client, P.ws
        work = lambda: _read(served, client, ws, sess, revs)     # noqa: E731
    else:
        work = None                      # it runs already: get() never calls it
    try:
        got = calls.get(key, work, wait_s=0)
    except MC.Pending:
        return 0
    calls.done(key)
    lost, was = _lost(c.store, P), c.store.meta(f"quality_lost:{P.id}") or "{}"
    for r in list(got["reviews"]):
        rid = r["review"]["review_id"]
        n = lost.get(rid, (0, 0))[0] + 1
        if got["changed"].get(rid) is not None:
            lost.pop(rid, None)
        elif n < LOST_TRIES:                 # looked at again before it counts as "not known"
            lost[rid] = (n, c.clock() + LOST_AGAIN_S)
            got["reviews"].remove(r)
        else:
            lost.pop(rid, None)
    if json.dumps(lost) != was:
        c.store.set_meta(f"quality_lost:{P.id}", json.dumps(lost))
    return _write(c.store, P, got, c.clock())


def _lost(store, P) -> dict:
    """Reviews whose commits git could not read: {id: [times, not before]}."""
    return json.loads(store.meta(f"quality_lost:{P.id}") or "{}")


def _sessions_due(store, P, since: float) -> list:
    """Ended sessions without a row, not known yet, or gone on since their row was written."""
    out = store.q(
        "SELECT s.session_id, s.task_id, s.role, s.phase, s.persona, s.ended_ts, s.outcome, s.data, "
        "CASE WHEN f.ended_ts < s.ended_ts THEN 0 ELSE COALESCE(f.tries, 0) END AS tries "
        "FROM sessions s LEFT JOIN session_facts f "
        "ON f.session_id = s.session_id WHERE s.project_id=? AND s.ended_ts >= ? "
        "AND (f.session_id IS NULL OR f.ended_ts < s.ended_ts OR (f.known = 0 AND f.tries < ?)) "
        "ORDER BY tries, s.ended_ts LIMIT ?", (P.id, since, TRIES, SESSIONS_A_SWEEP))
    trees: dict = {}
    for s in out:
        s["data"] = json.loads(s["data"] or "{}") if isinstance(s["data"], str) else (s["data"] or {})
        name = store.task_track(P.id, s["task_id"])
        if name not in trees:
            trees[name] = ((store.track(P.id, name) or {}).get("worktree") if name else "") \
                or P.profile.workspace
        s["dir"] = trees[name]
    return out


def rounds(reviews: list) -> list:
    """The reviews of one role, as rounds: [{sha, reviews, whole}]. The parts of a split review
    at one commit are one round, whole once every part is there. Another review at the same
    commit is a round of its own."""
    out: list = []
    for v in reviews:
        sp = ((v["result"] or {}).get("packet") or {}).get("split") or {}
        r = out[-1] if out else None
        if not (sp and r and r["sha"] == v["reviewed_sha"] and r["of"] == sp.get("of")
                and sp.get("part") not in r["parts"]):
            r = {"sha": v["reviewed_sha"], "reviews": [], "of": sp.get("of"), "parts": set()}
            out.append(r)
        r["reviews"].append(v)
        r["parts"].add(sp.get("part"))
        r["whole"] = not sp or len(r["parts"]) >= int(sp.get("of") or 0)
    return out


def _next_round(rs: list, i: int):
    """The round that answers round i: the next whole one at another commit, or the last one when
    it approved the same commit (the reviewer asked for nothing after all). False: one has begun
    and is not whole yet."""
    later = [r for r in rs[i + 1:] if r["sha"] != rs[i]["sha"]]
    if later:
        return next((r for r in later if r["whole"]), False)
    last = rs[-1]
    return last if last is not rs[i] and last["whole"] \
        and all(v["verdict"] == "APPROVED" for v in last["reviews"]) else None


def _reviews_due(store, P, since: float, lost: dict, now: float) -> list:
    """Each review that asked for something and has an answering round (or whose sprint ended).
    `lost`: reviews whose commits git could not read, {id: (times, not before)}."""
    from .states import TERMINAL
    out = []
    rows = store.q("SELECT DISTINCT r.task_id FROM reviews r WHERE r.project_id=? AND r.valid=1 AND "
                   "r.ts >= ? AND r.verdict != 'APPROVED' AND NOT EXISTS (SELECT 1 FROM "
                   "finding_facts f WHERE f.review_id = r.review_id)", (P.id, since))
    for r in rows:
        tid = r["task_id"]
        t = store.task(P.id, tid) or {}
        ended = t.get("state") in TERMINAL
        have = {x["review_id"] for x in store.q(
            "SELECT DISTINCT review_id FROM finding_facts WHERE project_id=? AND task_id=?",
            (P.id, tid))}
        have |= {k for k, (_, at) in lost.items() if now < at}
        # a review that ran early and was thrown away: nobody was asked anything
        gone = set((t.get("data") or {}).get("early_review_discarded") or [])
        by_role: dict = {}
        for v in store.q("SELECT review_id, task_id, reviewed_sha, role, verdict, result, ts FROM "
                         "reviews WHERE project_id=? AND task_id=? AND valid=1 ORDER BY ts, rowid",
                         (P.id, tid)):
            if v["review_id"] not in gone:
                v["result"] = json.loads(v["result"] or "{}")
                by_role.setdefault(v["role"], []).append(v)
        every = [x for vs in by_role.values() for x in rounds(vs)]
        for vs in by_role.values():
            rs = rounds(vs)
            for i, one in enumerate(rs):
                nxt = _next_round(rs, i)
                if not nxt and ended:        # another role may have looked at the next commit
                    ts = one["reviews"][-1]["ts"]
                    nxt = min((x for x in every if x["whole"] and x["sha"] != one["sha"]
                               and x["reviews"][0]["ts"] > ts),
                              key=lambda x: x["reviews"][0]["ts"], default=None)
                elif not nxt:
                    continue
                # what was asked between the two: the same commit once more, a part of a round
                # that never got whole
                mid = [v for r in rs[i + 1:] if r is not nxt for v in r["reviews"]
                       if nxt is None or v["ts"] <= nxt["reviews"][-1]["ts"]]
                for v in one["reviews"]:
                    if v["verdict"] != "APPROVED" and v["review_id"] not in have and v["ts"] >= since:
                        out.append({"review": v, "next": nxt, "mid": mid})
                if len(out) >= FINDINGS_A_SWEEP:
                    return out
    return out


def _own_files(ws, base: str, head: str, tid: str) -> list:
    """The files base..head changed, without the commits that name another sprint."""
    from .bookkeeping import other_sprint
    others = {sha for sha, subject in ws.commits(base, head) if other_sprint(subject, tid)}
    if not others:
        return list(ws.changed_files(base, head) or [])
    return sorted({f for sha, files in ws.commit_files(base, head) if sha not in others for f in files})


def _read(served, client, ws, sess: list, revs: list) -> dict:
    """On a thread: the router's answers, the agent server's and git's. Never the store."""
    a, failed = {}, []
    for s in sess:
        try:
            got = served(s["session_id"]) if served is not None else {}
        except Exception:                                        # noqa: BLE001
            failed.append(s["session_id"])       # an error never holds up the others
            continue
        if got is None:                  # the router is away, not "unknown" (that is an empty
            break                        # answer): asked again next time, no try used up
        a[s["session_id"]] = got
    if a:                                # it answers: those sessions are the trouble, not the router
        a.update({sid: {} for sid in failed})
    for s in sess:
        if s["session_id"] in a and not s["data"].get("tokens"):
            # only a session that ended by itself carries its tokens: a timeout, a stop and the
            # Lead's are counted from the messages
            try:
                s["data"]["tokens"] = sum_tokens(client.messages(s["session_id"], s["dir"]))
            except Exception:                                    # noqa: BLE001 (gone by now)
                pass
    b = {}
    for r in revs:
        v, n = r["review"], r["next"]
        if n is None or n["sha"] == v["reviewed_sha"]:
            b[v["review_id"]] = []
            continue
        try:
            b[v["review_id"]] = _own_files(ws, v["reviewed_sha"], n["sha"], v["task_id"])
        except Exception:                                        # noqa: BLE001
            b[v["review_id"]] = None
    return {"sessions": sess, "served": a, "reviews": revs, "changed": b}


def asked(review: dict) -> list:
    """[{severity, file, text}] of what a review asked for."""
    res = review.get("result") or {}
    out = [{"severity": str(f.get("severity") or ""), "file": str(f.get("file") or ""),
            "text": str(f.get("message") or "")} for f in res.get("findings") or []
           if isinstance(f, dict) and f.get("severity") in ("blocker", "major", "minor")]
    for sev, key in (("repair", "required_repairs"), ("evidence", "missing_evidence")):
        for x in res.get(key) or []:
            it = {"severity": sev, "file": "", "text": str(x)}
            if not any(same(it, f) for f in out):        # a finding said again as its repair
                out.append(it)
    return out


def same(a: dict, b: dict) -> bool:
    """Two reviews ask for the same thing: the same file (or none named) and mostly the same words."""
    from . import recovery as RC
    fa, fb = a["file"].lower(), b["file"].lower()
    return (fa == fb or not fa or not fb) \
        and RC.jaccard(RC.tokens(a["text"]), RC.tokens(b["text"])) >= RC.JACCARD


def outcome_of(item: dict, nxt, changed, mid=()) -> str:
    """What became of one finding (OUTCOMES), from the round of reviews after it and the files
    the sprint changed between the two ("" when git could not say)."""
    if any(same(item, x) for v in [*mid, *((nxt or {}).get("reviews") or [])] for x in asked(v)):
        return "again"
    if nxt is None:
        return "unchecked"
    if changed is None:
        return ""
    if any(not paper(f) for f in changed):
        return "fixed"
    return "paper" if changed else "dropped"


def _write(store, P, got: dict, now: float) -> int:
    n = 0
    with store.tx():
        for s in got["sessions"]:
            a = got["served"].get(s["session_id"])
            if a is None:
                continue
            toks = {k: int(v) for k, v in (s["data"].get("tokens") or {}).items()
                    if k in KINDS and isinstance(v, (int, float))}
            models = [str(m) for m in (a or {}).get("served_models") or []]
            known = bool(models) and not (a or {}).get("pending")
            store.x("INSERT OR REPLACE INTO session_facts (session_id, project_id, task_id, role, phase, "
                    "persona, ended_ts, outcome, known, models, backends, calls, errors, tokens, tries, "
                    "ts) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (s["session_id"], P.id, s["task_id"], s["role"], s["phase"], s["persona"],
                     s["ended_ts"], s["outcome"], int(known), json.dumps(models),
                     json.dumps((a or {}).get("backends") or []), int((a or {}).get("calls") or 0),
                     int((a or {}).get("errors") or 0), json.dumps(toks), int(s["tries"]) + 1, now))
            n += 1
        for r in got["reviews"]:
            v, nxt = r["review"], r["next"]
            items = asked(v) or [{"severity": "", "file": "", "text": ""}]
            for i, it in enumerate(items):
                store.x("INSERT OR REPLACE INTO finding_facts (review_id, n, project_id, task_id, role, "
                        "severity, file, text, reviewed_sha, next_review, next_sha, outcome, review_ts, "
                        "ts) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (v["review_id"], i, P.id, v["task_id"], v["role"], it["severity"],
                         it["file"][:300], it["text"][:400], v["reviewed_sha"],
                         nxt["reviews"][0]["review_id"] if nxt else "", nxt["sha"] if nxt else "",
                         outcome_of(it, nxt, got["changed"].get(v["review_id"]), r.get("mid") or ()), v["ts"],
                         now))
                n += 1
    return n


# ------------------------------------------------------------------ the measures

MEASURES: list = []                      # fn(store, P, tasks) -> dict | None, in page order


def measure(fn):
    MEASURES.append(fn)
    return fn


def pct(a: int, b: int):
    return round(100.0 * a / b, 1) if b else None


def _in(tasks: list) -> str:
    return "(" + ",".join("?" * len(tasks)) + ")"


@measure
def served_known(store, P, tasks):
    r = store.q("SELECT COUNT(*) AS n, SUM(known) AS k FROM session_facts WHERE project_id=? AND "
                f"task_id IN {_in(tasks)}", (P.id, *tasks))[0]
    return {"key": "served_known", "label": "Sessions and review calls whose real model is known", "unit": "%",
            "better": "higher", "value": pct(int(r["k"] or 0), int(r["n"] or 0)), "of": int(r["n"] or 0)}


@measure
def findings_fixed(store, P, tasks):
    rows = {r["outcome"]: int(r["n"]) for r in store.q(
        "SELECT outcome, COUNT(*) AS n FROM finding_facts WHERE project_id=? AND outcome != '' AND "
        f"text != '' AND task_id IN {_in(tasks)} GROUP BY outcome", (P.id, *tasks))}
    n = sum(rows.values())
    return {"key": "findings_fixed", "label": "Review findings that led to a change of code or tests",
            "unit": "%", "better": "higher", "value": pct(rows.get("fixed", 0), n), "of": n,
            "parts": [{"label": OUTCOMES[k], "n": rows[k]} for k in OUTCOMES if rows.get(k)]}


@measure
def rejections_useful(store, P, tasks):
    """Of the rejections whose findings are settled, those after which code or tests changed."""
    rows = store.q("SELECT review_id, MAX(outcome='fixed') AS good, MAX(outcome='again') AS again FROM "
                   f"finding_facts WHERE project_id=? AND outcome NOT IN ('', 'unchecked') AND task_id IN "
                   f"{_in(tasks)} GROUP BY review_id", (P.id, *tasks))
    good = sum(1 for r in rows if r["good"])
    kept = store.q("SELECT COUNT(*) AS n FROM events WHERE project_id=? AND kind='review_paper_only' AND "
                   f"task_id IN {_in(tasks)}", (P.id, *tasks))[0]["n"]
    return {"key": "rejections_useful", "label": "Rejections that led to a change of code or tests",
            "unit": "%", "better": "higher", "value": pct(good, len(rows)), "of": len(rows),
            "parts": [{"label": "reviews about documents only, turned into notes", "n": int(kept)}] if kept else []}


@measure
def approvals_missed(store, P, tasks):
    """Of the approvals a blind reviewer looked at again, those it would have sent back."""
    n = {"ok": 0, "rejected": 0, "none": 0}
    for r in store.q("SELECT data FROM tasks WHERE project_id=? AND data LIKE '%blind_review%' AND "
                     f"task_id IN {_in(tasks)}", (P.id, *tasks)):
        for word in (json.loads(r["data"] or "{}").get("blind_review") or {}).values():
            if word in n:
                n[word] += 1
    of = n["ok"] + n["rejected"]
    return {"key": "approvals_missed", "label": "Approvals a blind second reviewer would have sent back",
            "unit": "%", "better": "lower", "value": pct(n["rejected"], of), "of": of,
            "parts": [{"label": "blind reviews that could not be made", "n": n["none"]}] if n["none"] else []}


@measure
def lowered_judged(store, P, tasks):
    """Of the approved sprints that lowered a test expectation, those a second reviewer looked at."""
    seen: dict = {}
    for r in store.q("SELECT task_id, detail FROM events WHERE project_id=? AND kind='second_look' "
                     f"AND task_id IN {_in(tasks)}", (P.id, *tasks)):
        try:
            d = json.loads(r["detail"] or "{}")
        except ValueError:
            continue
        a = seen.setdefault(r["task_id"], [0, 0])
        a[0] = max(a[0], int(d.get("changes") or 0))
        a[1] += int(d.get("not_justified") or 0)
    n = sum(a[0] for a in seen.values())
    back = sum(1 for a in seen.values() if a[1])
    return {"key": "second_look", "label": "Lowered test expectations per finished sprint", "unit": "",
            "better": "lower", "value": round(n / len(tasks), 2) if seen else None, "of": len(tasks),
            "parts": [{"label": "sprints with one, judged by a second reviewer", "n": len(seen)},
                      {"label": "of these sent back", "n": back}]}


@measure
def sessions_per_sprint(store, P, tasks):
    n = int(store.q(f"SELECT COUNT(*) AS n FROM sessions WHERE project_id=? AND task_id IN {_in(tasks)}",
                    (P.id, *tasks))[0]["n"])
    return {"key": "sessions_per_sprint", "label": "Agent sessions per finished sprint", "unit": "",
            "better": "lower", "value": round(n / len(tasks), 1), "of": len(tasks)}


@measure
def agreed_checks(store, P, tasks):
    """What "done" asked of the checks agreed before the build (checks_done.py). None: nothing was."""
    from . import checks_done
    got = checks_done.counted(store, P, tasks)
    return got and {
        "key": "agreed_checks", "label": "Sprints whose agreed checks had no pass yet when they were handed in "
        "(seen so far; it proves nothing about the step)", "unit": "%", "better": "",
        "value": pct(got["held"], got["n"]), "of": got["n"]}


@measure
def big_sprints(store, P, tasks):
    """A sprint planned above the limit, with the parts it was split into: its agent sessions."""
    rows = {r["task_id"]: json.loads(r["data"] or "{}").get("size") or {} for r in store.q(
        f"SELECT task_id, data FROM tasks WHERE project_id=? AND data LIKE '%\"size\"%' AND task_id IN {_in(tasks)}",
        (P.id, *tasks))}
    split = {t: s.get("ids") or [] for t, s in rows.items() if s.get("state") == "split"}
    whole = {t: [] for t, s in rows.items() if s.get("state") == "whole" and s.get("lines")}

    def mean(which: dict):
        ids = [i for t, parts in which.items() for i in (t, *parts)]
        n = store.q(f"SELECT COUNT(*) AS n FROM sessions WHERE project_id=? AND task_id IN {_in(ids)}",
                    (P.id, *ids))[0]["n"] if ids else 0
        return round(n / len(which), 1) if which else None
    both = {**split, **whole}
    return {"key": "big_sprints", "label": "Agent sessions of a sprint planned above the size limit, with its parts",
            "unit": "", "better": "lower", "value": mean(both), "of": len(both),
            "parts": [{"label": k, "n": mean(w)} for k, w in (("split first", split), ("in one piece", whole)) if w]}


@measure
def red_on_main(store, P, tasks):
    """Merge Studio batches of tracks with one of these sprints."""
    red, main, n, want = 0, 0, 0, set(tasks)
    for r in store.q("SELECT kind, detail FROM events WHERE project_id=? AND kind IN "
                     "('track_studio_batch_red', 'track_studio_batch_green')", (P.id,)):
        try:
            d = json.loads(r["detail"] or "{}")
        except ValueError:                       # cut when it was stored
            continue
        if not want & set(d.get("sprints") or []):
            continue
        n += 1
        if r["kind"].endswith("_red"):
            red += 1
            main += d.get("on_main") is not False
    return {"key": "red_on_main", "label": "Studio checks of a merge that were red on main", "unit": "%",
            "better": "lower", "value": pct(main, n), "of": n,
            "parts": [{"label": "red before main moved", "n": red - main}] if red > main else []}


@measure
def picture_rounds(store, P, tasks):
    """Fix rounds a picture review asked for, per finished sprint that had one."""
    n: dict = {}
    for r in store.q("SELECT task_id, kind, COUNT(*) AS n FROM events WHERE project_id=? AND kind IN "
                     "('visual_approval_changes', 'fast_lane_vision_changes', 'pictures_to_owner') AND "
                     f"task_id IN {_in(tasks)} GROUP BY task_id, kind", (P.id, *tasks)):
        n.setdefault(r["task_id"], {})[r["kind"]] = int(r["n"])
    looked = set(n) | {r["task_id"] for r in store.q(
        "SELECT DISTINCT task_id FROM approvals WHERE project_id=? AND kind='visual' AND "
        f"task_id IN {_in(tasks)}", (P.id, *tasks))}
    rounds = sum(v for d in n.values() for k, v in d.items() if k != "pictures_to_owner")
    owner = sum("pictures_to_owner" in d for d in n.values())
    return {"key": "picture_rounds", "label": "Fix rounds of the picture review per sprint that had one",
            "unit": "", "better": "lower", "value": round(rounds / len(looked), 1) if looked else None,
            "of": len(looked),
            "parts": [{"label": "sprints whose last pictures went to the owner", "n": owner}] if owner else []}


STOPS = (                                 # (cause, how a stop's own words say it), the first that fits
    ("the owner's answer", re.compile(r"owner's answer|sprint_limit|needs? (?:the owner|victor)|user_action", re.I)),
    ("one of Foundry's limits", re.compile(
        r"sessions used|attempts used|budget used|max_task_minutes|red studio gates|no progress|"
        r"building sessions|findings repeat|BUILD stalled|parked:", re.I)),
    ("the review", re.compile(r"\breview", re.I)),
)


def stop_cause(kinds: dict, evidence: dict) -> str:
    """Why a sprint stood still, from the stop's own record. `kinds`: {decision id: its kind}."""
    from . import decision_policy as DP
    from .autoheal import infra_signature
    text = f"{evidence.get('blocker') or ''} {evidence.get('reason') or ''}"
    ids = [x for x in str(evidence.get("decision_id") or "").split(",") if x]
    if any(DP.category(kinds.get(x, "")) != DP.AUTOMATION for x in ids if kinds.get(x)):
        return STOPS[0][0]
    if infra_signature(text) or str(evidence.get("blocker_class") or "") in ("environment", "runtime_sync"):
        return "Studio, a slot or the tools"
    return next((name for name, rx in STOPS if rx.search(text)), "something else")


@measure
def blocked_hours(store, P, tasks):
    """Hours a finished sprint stood still (stopped, not working), by cause."""
    try:
        kinds = {r["decision_id"]: r["kind"] for r in store.q(
            f"SELECT decision_id, kind FROM decisions WHERE project_id=? AND task_id IN {_in(tasks)}",
            (P.id, *tasks))}
    except Exception:                                            # noqa: BLE001 (no decisions table)
        kinds = {}
    by: dict = {}
    open_: dict = {}
    for r in store.q("SELECT task_id, to_state, evidence, ts FROM transitions WHERE project_id=? AND "
                     f"task_id IN {_in(tasks)} ORDER BY id", (P.id, *tasks)):
        was = open_.pop(r["task_id"], None)
        if was:
            by[was[1]] = by.get(was[1], 0.0) + max(0.0, float(r["ts"]) - was[0]) / 3600
        if r["to_state"] in ("BLOCKED", "FAILED"):
            try:
                ev = json.loads(r["evidence"] or "{}")
            except ValueError:
                ev = {}
            open_[r["task_id"]] = (float(r["ts"]), stop_cause(kinds, ev if isinstance(ev, dict) else {}))
    return {"key": "blocked_hours", "label": "Hours a sprint stood still, per finished sprint", "unit": "h",
            "better": "lower", "value": round(sum(by.values()) / len(tasks), 1), "of": len(tasks),
            "parts": [{"label": f"hours for {k}", "n": round(v, 1)}
                      for k, v in sorted(by.items(), key=lambda x: -x[1]) if round(v, 1)]}


@measure
def walk_fixed(store, P, tasks):
    """Of the steps that did not work at the walk before, those that work now: the walks since
    the first of these sprints finished, up to the first sprint after them."""
    ends = {r["task_id"]: float(r["ts"]) for r in store.q(
        "SELECT task_id, MAX(ts) AS ts FROM transitions WHERE project_id=? AND to_state='COMPLETE' "
        "GROUP BY task_id", (P.id,))}
    mine = [ends[t] for t in tasks if t in ends]
    if not mine:
        return None
    after = [ts for ts in ends.values() if ts > max(mine)]
    was = fixed = steps = work = n = 0
    for r in store.q("SELECT detail FROM events WHERE project_id=? AND kind='player_walk' AND ts>=? "
                     "AND ts<?", (P.id, min(mine), min(after) if after else float("inf"))):
        try:
            d = json.loads(r["detail"] or "{}")
        except ValueError:
            continue
        n += 1
        was, fixed = was + int(d.get("was_broken") or 0), fixed + int(d.get("fixed") or 0)
        steps, work = steps + int(d.get("steps") or 0), work + int(d.get("ok") or 0)
    if not n:
        return None
    return {"key": "walk_fixed", "label": "Steps that did not work in a player walk and work in the next",
            "unit": "%", "better": "higher", "value": pct(fixed, was), "of": was,
            "parts": [{"label": "walks", "n": n}, {"label": "steps walked", "n": steps},
                      {"label": "of them work", "n": work}]}


@measure
def gate_no_product(store, P, tasks):
    from . import gate_faults
    return gate_faults.measure(store, P, tasks)


@measure
def lines_broken(store, P, tasks):
    from . import broken_lines
    return broken_lines.measure(store, P, tasks)


def models(store, P, tasks: list) -> list:
    """Per role and served model: sessions, calls and tokens."""
    agg: dict = {}
    for r in store.q("SELECT role, known, models, calls, tokens FROM session_facts WHERE project_id=? "
                     f"AND task_id IN {_in(tasks)}", (P.id, *tasks)):
        names = json.loads(r["models"] or "[]")
        a = agg.setdefault((r["role"] or "", " + ".join(names) if r["known"] else "not known"),
                           {"sessions": 0, "counted": 0, "calls": 0, **dict.fromkeys(KINDS, 0)})
        a["sessions"] += 1
        a["calls"] += int(r["calls"] or 0)
        toks = json.loads(r["tokens"] or "{}")
        a["counted"] += bool(sum(toks.values()))         # its tokens are known
        for k, v in toks.items():
            a[k] += int(v)
    return [{"role": k[0], "model": k[1], **v} for k, v in
            sorted(agg.items(), key=lambda x: (-x[1]["sessions"], x[0]))][:40]


def done_sprints(store, P, n: int) -> list:
    return [r["task_id"] for r in store.q(
        "SELECT task_id FROM transitions WHERE project_id=? AND to_state='COMPLETE' GROUP BY task_id "
        "ORDER BY MAX(ts) DESC LIMIT ?", (P.id, n))]


def build(store, P) -> dict:
    """{on, sprints, measures: [{key, label, unit, better, value, of, before, before_of, parts}],
    models}: the newest 25 finished sprints against the 25 before them."""
    from . import gate_faults
    flips = gate_faults.rows(store, P) if on(P) or gate_faults.on(P) else []
    if not on(P):
        return {"on": False, **({"flips": flips} if flips else {})}
    migrate(store)
    done = done_sprints(store, P, sum(n for _, n in WINDOWS))
    new, old = done[:WINDOWS[0][1]], done[WINDOWS[0][1]:]
    out = {"on": True, "sprints": len(new), "sprints_before": len(old), "measures": [], "models": [],
           "flips": flips}
    if not new:
        return out
    for fn in MEASURES:
        try:
            m = fn(store, P, new)
            if m is None:
                continue
            b = fn(store, P, old) if old else None
            m["before"], m["before_of"] = (b or {}).get("value"), int((b or {}).get("of") or 0)
        except Exception as e:                                   # noqa: BLE001 (one measure, not the page)
            m = {"key": fn.__name__, "label": fn.__name__, "error": type(e).__name__}
        out["measures"].append(m)
    out["models"] = models(store, P, new)
    return out


def testers(store, P) -> dict:
    """What is known about the tests and the picture reviewer themselves."""
    from . import broken_lines, picture_labels
    try:
        return {"broken": broken_lines.missed(store, P), "broken_on": broken_lines.count(P) > 0,
                "labels": picture_labels.status(store, P)}
    except Exception:                                            # noqa: BLE001 (not the page)
        return {}


def status(c) -> dict:
    """The heartbeat's `quality` block, counted again every SHOW_EVERY_S."""
    out, mem = {}, _mem(c)
    for pid, P in sorted(c.projects.items()):
        now = c.clock()
        at, block = mem.get(("shown", pid), (None, None))
        if block is None or now - at >= SHOW_EVERY_S or bool(block.get("on")) != on(P):
            try:
                block = build(c.store, P)
            except Exception as e:                               # noqa: BLE001
                block = {"on": on(P), "error": f"{type(e).__name__}: {e}"[:200]}
            mem[("shown", pid)] = (now, block)
        at, rep = mem.get(("replay", pid), (None, None))
        if rep is None or now - at >= REPLAY_EVERY_S:
            from . import replayset
            try:
                rep = replayset.status(c, P)
            except Exception as e:                               # noqa: BLE001
                rep = {"on": replayset.on(P), "error": f"{type(e).__name__}: {e}"[:200]}
            mem[("replay", pid)] = (now, rep)
        at, tst = mem.get(("testers", pid), (None, None))
        if tst is None or now - at >= TESTERS_EVERY_S:
            tst = testers(c.store, P)
            mem[("testers", pid)] = (now, tst)
        out[pid] = {**block, "replay": rep, **tst}
    return out
