"""The replay set: past reviews with a known fault, asked again ([automation] replay_set).

A persona, a prompt, a model order or the rules of a game can get worse without anybody noticing.
The replay set is up to `replay_cases` cases of this game's own past:

- **fault**: a commit whose review found a blocker or major fault in code or tests, which the sprint
  then changed and no later review asked for again; or a commit that was approved, and a blind second
  review of it found such a fault;
- **clean**: the last approved commit of a finished sprint that was never sent back.

Each case is kept as the packet the reviewer gets for that commit, built once more without the project's
memory (a lesson in it may name the very fault), so both sides of a comparison read the same words. The
cases are what the reviewer of that time found or passed: a real fault nobody saw counts against the
side that finds it, so a small loss on the clean cases needs a look. Three questions can be asked, each case several times for each side:

- `review`: does the reviewer reject the commit and name the known fault (its file, and its place or its words),
  and does it approve the clean ones?
- `build`: one call writes the sprint's files from its plan and the game's rules (no tools, no tests),
  and the project's reviewer judges the result. How many come back without a blocker or major fault in
  code? The sides may differ in the persona or in the rules (`rules_file`).
- `checks` (docs/plans/CHECKS_FIRST_PLAN.md, part 1): would checks agreed before the build have helped
  here? One side builds as `build` does. For the other the builder first writes, from the plan alone,
  the checks the work must pass, and the project's reviewer reads them against the plan and adds what is
  missing, once; the build then gets that list. For a fault case a judge persona is asked whether a check
  on the list would have failed on the fault the review found later. Its answers are a model's: the owner
  labels a sample of them on the Quality page, and the result says how often the two agree.

Nothing starts by itself and nothing is changed by a result: the owner reads it on the Quality page.
Two answers of one model differ too, so a difference counts only above twice its standard error over
the cases. The calls run on threads (model_calls); the store stays with the tick."""

from __future__ import annotations

import difflib
import hashlib
import json
import math
import re
import time
import zlib

from . import model_calls as MC
from . import review as R
from . import states as S
from .adapters.foundry import FoundryDenied, FoundryError
from .quality import paper, same

SETTING = "replay_set"
KINDS = ("fault", "clean")
MODES = ("review", "build", "checks")
SIDES = ("now", "new")
RULES = ("full", "short")                 # adapter.rule_texts(which)
AT_ONCE = 2                               # calls of one comparison side by side
TRIES = 2                                 # of one answer; then it is an error and not counted
STOP_ERRORS = 6                           # errors in a row of one side: something is wrong with the persona
OUT_S, OUT_MOST = 60.0, 60                # the router does not answer: ask again so often, so many times in a row
CLEAN_SHARE = 1 / 3
PACKET_MAX = 600_000
MIN_CASES = 8                             # fewer say nothing
NOTICE_EVERY_S = 900
BUILD_TOKENS = 32000
SOURCE_MAX = 90_000                       # characters: the answer writes every file whole
NEAR, WORDS = 20, 0.15                    # the known fault again: so many lines away, or so many words alike
CHECKS_MOST, ADD_MOST, CHECK_CHARS = 30, 10, 400     # of one list; of the reader; of one check
FAULTS_MOST, PLAN_MAX = 5, 60_000         # known faults of a case; characters of a plan file
LIST_TOKENS, JUDGE_TOKENS = 6000, 4000
SAMPLE, SHOWN, LABELS_MIN = 24, 4, 8      # judged lists the owner may label; at a time; before the share is said
SAMPLED = 3                               # comparisons all labelled whose lists the page still shows
NO_JUDGE = "no answer of the judge"

SCHEMA = """
CREATE TABLE IF NOT EXISTS replay_cases (
  case_id TEXT PRIMARY KEY, project_id TEXT, task_id TEXT, sha TEXT, base TEXT, kind TEXT, review_id TEXT,
  faults TEXT, scope TEXT, title TEXT, chars INTEGER, packet BLOB, state TEXT, ts REAL);
CREATE TABLE IF NOT EXISTS replay_runs (
  run_id TEXT PRIMARY KEY, project_id TEXT, mode TEXT, now_side TEXT, new_side TEXT, grader TEXT,
  times INTEGER, cases TEXT, state TEXT, note TEXT, by_who TEXT, started REAL, ended REAL);
CREATE TABLE IF NOT EXISTS replay_results (
  run_id TEXT, case_id TEXT, side TEXT, n INTEGER, good INTEGER, verdict TEXT, model TEXT, tokens INTEGER,
  seconds REAL, error TEXT, ts REAL, PRIMARY KEY (run_id, case_id, side, n));
CREATE TABLE IF NOT EXISTS replay_lists (
  run_id TEXT, case_id TEXT, n INTEGER, checks TEXT, added INTEGER, named INTEGER, line INTEGER, why TEXT,
  model TEXT, tokens INTEGER, judge_tokens INTEGER, label TEXT, source TEXT, ts REAL,
  PRIMARY KEY (run_id, case_id, n));
"""

BUILD = (
    "You build one sprint of a software project in a single answer, without tools. The rules of the "
    "project, the sprint's plan and the files as they are now follow. Write every file that changes, "
    "whole. Change only files the plan allows. You cannot run tests; write them where the rules ask for "
    "them. Answer with the JSON object the schema describes.")
BUILD_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["files"], "properties": {"files": {
        "type": "array", "items": {"type": "object", "additionalProperties": False,
                                   "required": ["path", "content"],
                                   "properties": {"path": {"type": "string"}, "content": {"type": "string"}}}}}}
LIST = (
    "You are about to build one sprint of a software project. Before any code is written, you and a reader "
    "agree on the checks the finished work must pass. The sprint's plan follows, as it stands before the work; "
    "you have nothing else. Write "
    "the checks you would agree to. Each is one thing that can be run or looked at and that passes or fails: "
    "what is done, and what must be seen. Make each specific to this sprint. Cover every acceptance line of the "
    f"plan, and what the plan asks for without a line of its own. At most {CHECKS_MOST} checks. Answer with the "
    "JSON object the schema describes.")
READ = (
    "A builder is about to build the sprint whose plan follows, and wrote the checks below that the finished "
    "work must pass. Read the checks against the plan. Add the checks that are missing: something the plan asks "
    "for that no check would catch, or a way the work could go wrong while every check still passes. Do not "
    f"repeat or reword a check that is there. An empty list is a good answer. At most {ADD_MOST}. Answer with the "
    "JSON object the schema describes.")
JUDGE = (
    "Before a sprint was built, its builder and a reader agreed on the list of checks below. Later a review of "
    "the built work found the fault or faults that follow the list. Would a check on this list, run as it is "
    "written, have failed on work with one of these faults? Judge the checks as written. A check about the same "
    "file or feature that would still pass does not count, and neither does a check that could only be read to "
    "mean it. Answer with the JSON object the schema describes: named (true or false), line (the number of the "
    "check that would have failed; 0 when none), why (one or two sentences).")
_STRINGS = {"type": "array", "items": {"type": "string"}}
LIST_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["checks"], "properties": {"checks": _STRINGS}}
READ_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["add"], "properties": {"add": _STRINGS}}
JUDGE_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["named", "line", "why"], "properties": {
    "named": {"type": "boolean"}, "line": {"type": "integer"}, "why": {"type": "string"}}}
WITH_CHECKS = ("\n\n# The checks agreed before this build\n\nYou and a reader agreed on these before any code "
               "was written. The finished work must pass each of them.\n\n")
NO_TESTS = ("this diff was written in one answer without tools: there is no test evidence, no log and no closing "
            "step, and none is to be asked for. Judge the code")


class Unfit(ValueError):
    """This case can never be built in one answer: it is left out, for both sides."""


def on(P) -> bool:
    from .automation import get
    return bool(get(P, SETTING))


def _num(P, key: str, low: int, high: int) -> int:
    from .automation import get
    try:
        return max(low, min(high, int(get(P, key))))
    except (KeyError, TypeError, ValueError):
        return low


def migrate(store) -> None:
    if not getattr(store, "_replay_ready", False):
        for stmt in SCHEMA.split(";"):
            if stmt.strip():
                store.x(stmt)
        store._replay_ready = True


# --------------------------------------------------------------------- the cases

def _code_faults(res: dict) -> list:
    return [{"file": f["file"], "line": f.get("line"), "text": f["message"][:600]} for f in (res or {}).get("findings") or []
            if f.get("severity") in ("blocker", "major") and f.get("file") and not paper(f["file"])
            and f.get("kind") not in ("evidence", "paperwork")]


def candidates(store, P, want: int, skip=()) -> list:
    """[{task, sha, kind, review, faults}], newest first, at most one of a sprint, more than are wanted:
    some cannot be kept. Whether the code really changed for a fault is asked of git later (`_keep`)."""
    from . import review_rule
    faults, clean = [], []
    done = [r["task_id"] for r in store.q(
        "SELECT task_id FROM tasks WHERE project_id=? AND state=? ORDER BY updated_ts DESC", (P.id, S.COMPLETE))]
    n_clean = 3 * int(want * CLEAN_SHARE)
    for tid in done:
        if tid in skip:
            continue
        if len(faults) >= 3 * want and len(clean) >= n_clean:
            break
        revs = [r for r in store.reviews(P.id, tid) if r["valid"]
                and not ((r["result"] or {}).get("packet") or {}).get("split")]
        blind = {(r["result"]["packet"] or {}).get("blind_of"): r for r in revs if review_rule.is_blind(r)}
        plain = [r for r in revs if not review_rule.is_blind(r)]
        got = None
        for i, r in enumerate(plain):
            row, after = (blind.get(r["review_id"]), "") if r["verdict"] == "APPROVED" else (r, "")
            if row is None or row["verdict"] != "CHANGES_REQUIRED":
                continue
            left = _code_faults(row["result"])
            later = [x for x in plain[i + 1:] if x["reviewed_sha"] != r["reviewed_sha"]]
            left = [f for f in left if later and not any(
                same(f, {"file": g.get("file") or "", "text": g.get("message") or ""})
                for x in later for g in (x["result"] or {}).get("findings") or [])]
            if left:
                after = later[0]["reviewed_sha"]
                got = {"task": tid, "sha": r["reviewed_sha"], "kind": "fault", "review": row["review_id"],
                       "faults": left[:5], "after": after}
                if r["verdict"] == "APPROVED":
                    break                                  # a fault that a reviewer missed: the best case
        if got:
            faults.append(got)
        elif plain and all(r["verdict"] == "APPROVED" for r in revs) and not store.q(
                "SELECT 1 FROM transitions WHERE project_id=? AND task_id=? AND from_state=?",
                (P.id, tid, S.COMPLETE)):
            clean.append({"task": tid, "sha": plain[-1]["reviewed_sha"], "kind": "clean",
                          "review": plain[-1]["review_id"], "faults": [], "after": ""})
    return faults + clean[:n_clean]


def collect(c, P) -> str:
    """The owner asked for (new) cases: they are built one per tick (`_build_one`)."""
    migrate(c.store)
    want = _num(P, "replay_cases", 3, 100)
    have = {r["task_id"]: r for r in c.store.q("SELECT task_id, kind, state FROM replay_cases WHERE project_id=?", (P.id,))}
    todo = candidates(c.store, P, want, have)
    room = {k: want - int(want * CLEAN_SHARE) if k == "fault" else int(want * CLEAN_SHARE) for k in KINDS}
    for r in have.values():
        room[r["kind"]] -= r["state"] == "on"
    c.store.set_meta(f"replay_todo:{P.id}", json.dumps({"todo": todo, "room": room, "left_out": 0}))
    return f"{len(todo)} past sprint(s) are looked at for {max(0, room['fault'])} cases with a known fault and " \
           f"{max(0, room['clean'])} without one"


def _todo(store, P) -> dict:
    return json.loads(store.meta(f"replay_todo:{P.id}") or "{}")


def _build_one(c, P) -> None:
    if (c.store.project(P.id) or {}).get("paused"):
        return
    d = _todo(c.store, P)
    todo = [x for x in d.get("todo") or [] if d["room"].get(x["kind"], 0) > 0]
    if not todo:
        if d.get("todo"):
            c.store.set_meta(f"replay_todo:{P.id}", json.dumps({**d, "todo": []}))
        return
    x = todo.pop(0)
    try:
        why = _keep(c, P, x)
    except Exception as e:                                        # noqa: BLE001 (one old commit)
        why = f"{type(e).__name__}: {e}"[:200]
    if why:
        d["left_out"] = int(d.get("left_out") or 0) + 1
        c.store.event(P.id, x["task"], "replay_case_left_out", detail={"sha": x["sha"], "why": why})
    else:
        d["room"][x["kind"]] -= 1
    c.store.set_meta(f"replay_todo:{P.id}", json.dumps({**d, "todo": todo}))


def _keep(c, P, x: dict) -> str:
    t = c.store.task(P.id, x["task"])
    if x["after"] and not {f["file"] for f in x["faults"]} & set(P.ws.changed_files(x["sha"], x["after"])):
        return "the file of the fault was not changed after it"
    ver = c.store.q("SELECT set_id FROM verifications WHERE project_id=? AND task_id=? AND revision=? "
                    "ORDER BY id DESC LIMIT 1", (P.id, x["task"], x["sha"]))
    t = {**t, "verification_id": ver[0]["set_id"] if ver else ""}
    prep = c._review_prepare(P, t, x["sha"], early=True, blind="replay")
    if not prep:
        return "its diff does not fit one packet, or there is no reviewer"
    c._end_review_binding(P, prep["rsid"], "aborted")             # nothing was asked
    if len(prep["packet"]) > PACKET_MAX:
        return "its packet is too big"
    cid = hashlib.sha256(f"{P.id}:{x['task']}:{x['sha']}".encode()).hexdigest()[:12]
    c.store.x("INSERT OR REPLACE INTO replay_cases (case_id, project_id, task_id, sha, base, kind, review_id, "
              "faults, scope, title, chars, packet, state, ts) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'on',?)",
              (cid, P.id, x["task"], x["sha"], t["data"].get("task_base") or t["base_sha"] or "", x["kind"], x["review"],
               json.dumps(x["faults"]), json.dumps(list(prep["scope"] or [])), str(t.get("title") or "")[:200],
               len(prep["packet"]), zlib.compress(prep["packet"].encode("utf-8", "replace")), c.clock()))
    return ""


def set_case(c, P, case_id: str, state: str) -> str:
    migrate(c.store)
    r = c.store.q("SELECT task_id FROM replay_cases WHERE project_id=? AND case_id=?", (P.id, case_id))
    if not r or state not in ("on", "off"):
        raise ValueError("unknown case")
    c.store.x("UPDATE replay_cases SET state=? WHERE case_id=?", (state, case_id))
    return f"{r[0]['task_id']} is {'in' if state == 'on' else 'out of'} the replay set"


# ----------------------------------------------------------------- a comparison

def start(c, P, mode: str, now: dict, new: dict, by: str) -> str:
    """now/new: {persona, rules}. Raises ValueError with what is missing."""
    migrate(c.store)
    if not on(P):
        raise ValueError(f"the replay set is off for this project (Settings, {SETTING})")
    if mode not in MODES:
        raise ValueError(f"mode is one of {', '.join(MODES)}")
    if running(c.store, P):
        raise ValueError("a comparison runs already; stop it first")
    if _todo(c.store, P).get("todo"):
        raise ValueError("the cases are still being collected")
    grader = P.profile.persona("reviewer")
    own = grader if mode == "review" else P.profile.persona("implementer")
    name = lambda v: str(v or "").strip()[:120]                   # noqa: E731
    sides = [{"persona": name(s.get("persona")) or own,
              **({"rules": str(s.get("rules") or "full")} if mode != "review" else {})} for s in (now, new)]
    if mode == "checks":
        # one builder with and without the list; who reads the checks and who judges them is said with it
        judge = name(new.get("judge")) or P.profile.persona(
            "deep_reviewer" if P.profile.roles.get("deep_reviewer") else "reviewer")
        sides[1] = {**sides[0], "checks": True, "reader": grader, "judge": judge}
        if grader == sides[0]["persona"]:
            raise ValueError(f"{grader} would read its own checks; build with another persona than the reviewer")
        if judge == sides[0]["persona"]:
            raise ValueError(f"{judge} would judge its own checks; name another judge")
    if sides[0] == sides[1]:
        raise ValueError("both sides are the same")
    rows = c.store.q("SELECT case_id, kind FROM replay_cases WHERE project_id=? AND state='on' ORDER BY ts, case_id",
                     (P.id,))
    if mode != "review":
        texts = getattr(P.adapter, "rule_texts", None)
        for s in sides:
            if s["rules"] not in RULES or not callable(texts) or not texts(s["rules"]):
                raise ValueError(f"this project has no {s['rules']!r} rules to build with")
    if len(rows) < MIN_CASES:
        raise ValueError(f"the replay set has {len(rows)} cases; collect at least {MIN_CASES}")
    rid = f"replay-{int(c.clock())}"
    while c.store.q("SELECT 1 FROM replay_runs WHERE run_id=?", (rid,)):     # stopped and started in one second
        rid += "b"
    c.store.x("INSERT INTO replay_runs (run_id, project_id, mode, now_side, new_side, grader, times, cases, state, "
              "note, by_who, started, ended) VALUES (?,?,?,?,?,?,?,?,'running','',?,?,0)",
              (rid, P.id, mode, json.dumps(sides[0]), json.dumps(sides[1]), grader, _num(P, "replay_runs", 1, 10),
               json.dumps([r["case_id"] for r in rows]), by, c.clock()))
    c.store.event(P.id, "", "replay_started", detail={"run_id": rid, "mode": mode, "now": sides[0], "new": sides[1],
                                                      "cases": len(rows), "by": by})
    return f"{rid}: {len(rows)} cases, {_num(P, 'replay_runs', 1, 10)} times for each side"


def running(store, P) -> dict | None:
    r = store.q("SELECT * FROM replay_runs WHERE project_id=? AND state='running' ORDER BY started DESC LIMIT 1", (P.id,))
    return {**r[0], **{k: json.loads(r[0][k]) for k in ("now_side", "new_side", "cases")}} if r else None


def stop(c, P, note: str = "stopped by the owner") -> str:
    migrate(c.store)
    run = running(c.store, P)
    if not run:
        raise ValueError("no comparison runs")
    _end(c, P, run, "stopped", note)
    return f"{run['run_id']} is stopped"


def _end(c, P, run: dict, state: str, note: str = "") -> None:
    c.store.x("UPDATE replay_runs SET state=?, note=?, ended=? WHERE run_id=?", (state, note[:300], c.clock(), run["run_id"]))
    for ck, sid in list(c.__dict__.get("_replay_calls", {}).items()):
        if ck[1:3] == (P.id, run["run_id"]):                      # an answer still under way is not read
            c._replay_calls.pop(ck)
            MC.of(c).done(ck)
            c._end_review_binding(P, sid, "aborted")
    built = (c.__dict__.get("_replay_mem", {}).get(run["run_id"]) or {}).get("built") or {}
    cases = c.store.q("SELECT cases FROM replay_runs WHERE run_id=?", (run["run_id"],))
    run = {**run, "cases": json.loads(cases[0]["cases"]) if cases else run["cases"]}
    for ck, kept in list(built.items()):
        kept["stopped"] = True                                    # its thread asks nothing more
        if ck[3] in run["cases"]:
            _keep_list(c, ck, _list_of(kept))                     # an agreed list is paid for: it stays
    built.clear()
    got = result(c.store, {**run, "state": state})
    c.store.event(P.id, "", "replay_ended", detail={"run_id": run["run_id"], "state": state, "note": note[:300], **got})


def tick(c, P) -> None:
    """One small step for a project whose replay set is on. Never raises."""
    was = c.__dict__.setdefault("_replay_on", {})
    try:
        if not on(P):
            if was.get(P.id, True):                               # switched off, or a restart since
                migrate(c.store)
                run = running(c.store, P)
                if run:
                    _end(c, P, run, "stopped", "the replay set was switched off")
                was[P.id] = False
            return
        was[P.id] = True
        migrate(c.store)
        _build_one(c, P)
        run = running(c.store, P)
        if run:
            _step(c, P, run)
        _notice(c, P)
    except Exception as e:                                        # noqa: BLE001
        c.log(f"{P.id}: replay set: {type(e).__name__}: {e}")


def _step(c, P, run: dict) -> None:
    rid, calls = run["run_id"], c.__dict__.setdefault("_replay_calls", {})
    mem = c.__dict__.setdefault("_replay_mem", {}).setdefault(rid, {
        "tries": {}, "bad": dict.fromkeys(SIDES, 0), "again": 0.0, "out": 0, "built": {}})
    for ck in [k for k in calls if k[1:3] == (P.id, rid)]:
        if ck not in calls:                                       # one before it ended the run
            continue
        try:
            _take(c, P, run, ck, mem)
        except MC.Pending:
            continue
    if not running(c.store, P):
        return
    run = running(c.store, P)                                     # a case may have been left out
    done = {(r["case_id"], r["side"], r["n"]) for r in c.store.q(
        "SELECT case_id, side, n FROM replay_results WHERE run_id=?", (rid,))}
    # side by side and round by round: whatever changes during the hours changes for both
    todo = [(cid, side, n) for n in range(run["times"]) for cid in run["cases"] for side in SIDES
            if (cid, side, n) not in done]
    if not todo:
        return _end(c, P, run, "done")
    bad = max(SIDES, key=lambda s: mem["bad"][s])
    if mem.get("no_judge", 0) >= STOP_ERRORS:
        # the builds would be paid to the end, and the question about the lists would have no answer
        return _end(c, P, run, "stopped", f"the judge {run['new_side'].get('judge')} gave no answer {mem['no_judge']} times "
                                          f"in a row; the last: {mem.get('judge_last')}")
    if mem["bad"][bad] >= STOP_ERRORS or mem["out"] >= OUT_MOST:
        who = run[bad + "_side"]
        return _end(c, P, run, "stopped", f"{mem['out']} times in a row there was no answer; the last: {mem.get('last')}"
                    if mem["out"] >= OUT_MOST else
                    f"{mem['bad'][bad]} answers with the checks in a row failed (builder {who['persona'][:40]}, "
                    f"reader {str(who.get('reader'))[:40]}); the last: {mem.get('last')}" if who.get("checks") else
                    f"{mem['bad'][bad]} calls of {who['persona']} ({bad}) in a row failed; the last: "
                    f"{mem.get('last')}")
    proj = c.store.project(P.id) or {}
    if proj.get("paused") or c.clock() < mem["again"]:
        return
    for cid, side, n in todo:
        if len([k for k in calls if k[1:3] == (P.id, rid)]) >= AT_ONCE:
            return
        ck = ("replay", P.id, rid, cid, side, n)
        if ck in calls:
            continue
        case = c.store.q("SELECT * FROM replay_cases WHERE case_id=?", (cid,))
        if not case:                                               # nobody removes one; a store of old
            _write(c, ck, error="the case is gone")
            continue
        sid = f"{rid}-{cid}-{side}-{n}"
        who = run[f"{side}_side"]
        try:
            c._bind(P, sid, case[0]["task_id"], rid, "reviewer", who["persona"])
        except Exception as e:                                    # noqa: BLE001
            # the binding's error hides the router's own; nothing was asked, so a time-out only waits
            e = e.__context__ if isinstance(e.__context__, FoundryError) else e
            _failed(c, P, ck, mem, e, asked=False)
            return
        try:
            work = _review_work(P, run, case[0], who, sid) if run["mode"] == "review" \
                else _build_work(c, P, run, case[0], who, sid, mem["built"].setdefault(ck, {}))
        except Exception as e:                                    # noqa: BLE001 (its plan cannot be read)
            c._end_review_binding(P, sid, "aborted")
            _failed(c, P, ck, mem, Unfit(f"{type(e).__name__}: {e}"))
            return
        calls[ck] = sid
        try:
            _take(c, P, run, ck, mem, work, wait_s=0)
        except MC.Pending:
            continue
        now = running(c.store, P)
        if c.clock() < mem["again"] or not now or now["cases"] != run["cases"]:
            return


def _review_work(P, run: dict, case: dict, who: dict, sid: str):
    from . import review_rule
    prep = {"persona": who["persona"], "rsid": sid, "words": R.with_operator_ids(review_rule.words(P), []), "max_tokens": _tokens(P),
            "packet": zlib.decompress(case["packet"]).decode("utf-8")}
    from .engine import Coordinator

    def work() -> dict:
        t0 = time.monotonic()
        text, meta, err = Coordinator._review_call(P, prep)
        if err is not None:
            raise err
        res = R.validate(text, project_id=P.id, task_id=case["task_id"], head_sha=case["sha"], scope=[])
        return {"res": res, "meta": meta or {}, "seconds": time.monotonic() - t0}
    return work


def _tokens(P) -> int:
    return int(R.packet_budget(P.profile.review)["max_tokens"] or 4000)


class Stopped(RuntimeError):
    """The comparison ended while this answer was under way: nothing more is asked for it."""


def _go(kept: dict) -> None:
    if kept.get("stopped"):
        raise Stopped("the comparison ended")


def _only_waits(e: Exception) -> bool:
    """A limit, or a router that is away: nobody's answer, and asked again later (`_failed`)."""
    if isinstance(e, FoundryDenied):
        return e.category not in ("config", "auth")
    return isinstance(e, FoundryError) and not re.search(r"HTTP \d|timed? ?out", f"{type(e).__name__}: {e}"[:200], re.I)


def _plan_before(ws, spec, case: dict) -> tuple:
    """(text, "plan" | "spec"): what the list is written from. The sprint's plan file as it was before
    its first commit, whole: no tick and no note of the work that followed. A project without a plan
    file, or a plan that came with the sprint, gives the short spec the build gets."""
    data = spec.data if isinstance(spec.data, dict) else {}
    rel, text = str(data.get("plan") or ""), ""
    if rel and case["base"]:
        try:
            text = ws.show_at(case["base"], rel) or ""
        except Exception:                                         # noqa: BLE001 (not there at that commit)
            text = ""
    if text.strip():
        return "# The sprint's plan\n\n" + text[:PLAN_MAX], "plan"
    return "# The sprint\n\n" + spec.spec + "\n\nFiles it may change: " + ", ".join(spec.scope), "spec"


def _build_work(c, P, run: dict, case: dict, who: dict, sid: str, kept: dict):
    """`kept` holds what is paid for: the builder's checks, the agreed list, the finished build, its
    review. When a later call fails, only that one is asked again."""
    from . import plan_reading, review_rule
    from .engine import Coordinator
    with plan_reading.as_today():                                 # what a sprint is told today, for both sides
        spec, _from, _notes = c._reviewed_spec(P, case["task_id"], case["sha"])
    rules, base, ws = P.adapter.rule_texts(who["rules"]), case["base"], P.ws
    words, tokens, grader, foundry = R.with_operator_ids(review_rule.words(P), []), _tokens(P), run["grader"], P.foundry
    plan = "# The sprint\n\n" + spec.spec + "\n\nFiles it may change: " + ", ".join(spec.scope)
    faults = json.loads(case["faults"] or "[]") if case["kind"] == "fault" else []
    listed, source = _plan_before(ws, spec, case) if who.get("checks") else ("", "")

    def build() -> None:
        if not base or base == case["sha"] or not ws.is_ancestor(base, case["sha"]):
            # a track that was rebased and opened again: at that base stand the finished sprint's
            # files and its plan, so both sides would be shown the answer
            raise Unfit("its stored start is not a commit before its work")
        files = {f["path"]: ws.show_at(base, f["path"]) or "" for f in ws.diff_files(base, case["sha"])
                 if not f.get("binary") and not paper(f["path"])}
        if sum(map(len, files.values())) > SOURCE_MAX:
            raise Unfit("the sprint's files are too big for one answer")
        if who.get("checks") and "checks" not in kept:
            kept["source"] = source
            _agree(foundry, who, sid, listed, kept)
        if who.get("checks") and faults and "named" not in kept and "no_judge" not in kept:
            # question A is about the list alone: it is asked before the build, so a list whose
            # build fails is judged too, and a judge that fails takes no build with it
            try:
                kept.update(_named(foundry, who, sid, kept["checks"], faults, kept))
            except Exception as e:                                # noqa: BLE001
                if isinstance(e, Stopped) or _only_waits(e):
                    raise
                kept["no_judge"] = f"{type(e).__name__}: {e}"[:200]
        _go(kept)
        raw, meta = foundry.chat(who["persona"], [
            {"role": "system", "content": BUILD},
            {"role": "user", "content": "# Rules\n\n" + rules + "\n\n" + plan
             + (WITH_CHECKS + numbered(kept["checks"]) if who.get("checks") else "")
             + "\n\n# The files now\n\n" + "\n\n".join(
                 f"## {p}\n" + (f"```\n{s}\n```" if s else "(does not exist)") for p, s in files.items())}],
            session_id=sid, schema=BUILD_SCHEMA, max_tokens=BUILD_TOKENS)
        m = re.search(r"\{.*\}", raw or "", re.S)
        wrote = {str(f["path"]).replace("\\", "/"): str(f["content"]) for f in (json.loads(m.group(0)) if m else {})
                 .get("files") or [] if isinstance(f, dict) and f.get("path")}
        if not wrote:
            raise ValueError("the answer holds no file")
        diffs = {p: "\n".join(difflib.unified_diff(files.get(p, "").splitlines(), s.splitlines(), f"a/{p}", f"b/{p}",
                                                   lineterm="")) for p, s in wrote.items()}
        head = hashlib.sha1(json.dumps(wrote, sort_keys=True).encode("utf-8", "replace")).hexdigest()
        packet, info = R.build_packet(
            project_id=P.id, task_id=case["task_id"], title=spec.title, spec=spec.spec, scope=spec.scope, base=base or "0" * 40,
            head=head, commits=[], verification=[], patch=lambda p: diffs[p], evidence=[],
            files=[{"path": p, "binary": False, "added": d.count("\n+"), "deleted": d.count("\n-")} for p, d in diffs.items()],
            priority=lambda f: R.default_diff_priority(f["path"], spec, False), contract={"phase": "build"},
            provenance={"spec_from": f"revision {case['sha']}", "notes": [NO_TESTS]},
            budget=R.packet_budget(P.profile.review))
        if info["insufficient"]:
            raise ValueError(info["insufficient"])
        kept.update(packet=packet, head=head, meta=meta or {})

    def work() -> dict:
        t0 = time.monotonic()
        if "packet" not in kept:
            build()
            kept["seconds"] = time.monotonic() - t0
            t0 = time.monotonic()
        if "res" not in kept:
            _go(kept)
            text, m2, err = Coordinator._review_call(P, {"persona": grader, "rsid": sid, "words": words, "max_tokens": tokens,
                                                         "packet": kept["packet"]})
            if err is not None:
                raise err
            kept.update(res=R.validate(text, project_id=P.id, task_id=case["task_id"], head_sha=kept["head"], scope=[]),
                        m2=m2 or {})
        use = [_used(x) for x in (kept["meta"], kept["m2"])] + [int(kept.get("list_tokens") or 0)]
        return {"res": kept["res"], "meta": {**kept["meta"], "usage": {"total_tokens": sum(use)}},
                "seconds": kept["seconds"] + time.monotonic() - t0, "list": _list_of(kept)}
    return work


def _used(meta) -> int:
    return int(((meta or {}).get("usage") or {}).get("total_tokens") or 0)


def _json(raw: str) -> dict:
    m = re.search(r"\{.*\}", raw or "", re.S)
    try:
        got = json.loads(m.group(0)) if m else {}
    except ValueError:
        got = {}
    return got if isinstance(got, dict) else {}


def _lines(got, most: int) -> list:
    """The checks of one answer: one line each, none twice, none empty."""
    out: list = []
    for x in got if isinstance(got, list) else []:
        if isinstance(x, dict):
            x = x.get("check") or x.get("text") or ""
        s = " ".join(str(x).split())[:CHECK_CHARS] if isinstance(x, str) else ""
        if s and s.lower() not in {o.lower() for o in out}:
            out.append(s)
    return out[:most]


def numbered(checks: list) -> str:
    return "\n".join(f"{i}. {s}" for i, s in enumerate(checks, 1))


def fault_lines(faults: list) -> list:
    """The known faults as the judge reads them, and as the owner does for a label."""
    return [f"{f['file']}" + (f", line {f['line']}" if f.get("line") else "") + f": {f['text']}" for f in faults[:FAULTS_MOST]]


def _ask(foundry, kept: dict, sid: str, persona: str, system: str, user: str, schema: dict, most: int, read, paid: str):
    """One question, asked once more when its answer cannot be read. Its tokens go to `kept[paid]` as
    they are spent, whatever comes of the answer. -> (what `read` made of it, meta)"""
    last = None
    for _ in range(2):
        _go(kept)
        raw, meta = foundry.chat(persona, [{"role": "system", "content": system}, {"role": "user", "content": user}],
                                 session_id=sid, schema=schema, max_tokens=most)
        kept[paid] = int(kept.get(paid) or 0) + _used(meta)
        try:
            return read(_json(raw)), meta or {}
        except ValueError as e:
            last = e
    raise last


def _agree(foundry, who: dict, sid: str, plan: str, kept: dict) -> None:
    """The list: the builder writes it from the plan alone, the reader adds what is missing, once.
    The builder's part is kept when the reader's call fails."""
    def own_of(got: dict) -> list:
        out = _lines(got.get("checks"), CHECKS_MOST)
        if not out:
            raise ValueError("the answer holds no check")
        return out
    if "own" not in kept:
        kept["own"], _m = _ask(foundry, kept, sid, who["persona"], LIST, plan, LIST_SCHEMA, LIST_TOKENS, own_of, "list_tokens")
    own = kept["own"]

    def more_of(got: dict) -> list:
        if not isinstance(got.get("add"), list):
            raise ValueError("the reader's answer cannot be read")
        return [s for s in _lines(got["add"], ADD_MOST) if s.lower() not in {o.lower() for o in own}]
    more, _m = _ask(foundry, kept, sid, who["reader"], READ, plan + "\n\n# The builder's checks\n\n" + numbered(own),
                    READ_SCHEMA, LIST_TOKENS, more_of, "list_tokens")
    kept.update(checks=own + more, added=len(more))


def _named(foundry, who: dict, sid: str, checks: list, faults: list, kept: dict) -> dict:
    """Question A: would a check on this list have failed on the fault the review found later?"""
    def read(got: dict) -> dict:
        if not isinstance(got.get("named"), bool):
            raise ValueError("the judge's answer cannot be read")
        try:
            line = int(got.get("line") or 0)
        except (TypeError, ValueError):
            line = 0
        return {"named": got["named"], "line": line if 0 < line <= len(checks) else 0, "why": str(got.get("why") or "")[:600]}
    got, meta = _ask(foundry, kept, sid, who["judge"], JUDGE,
                     "# The checks\n\n" + numbered(checks) + "\n\n# What the review found later\n\n"
                     + "\n".join("- " + x for x in fault_lines(faults)), JUDGE_SCHEMA, JUDGE_TOKENS, read, "judge_tokens")
    return {**got, "judge_model": str(meta.get("served_model") or "")}


def _list_of(kept: dict) -> dict | None:
    kept = dict(kept or {})              # its thread may still be writing to it
    return {k: kept.get(k) for k in ("checks", "added", "list_tokens", "named", "line", "why", "judge_tokens",
                                     "judge_model", "source", "no_judge")} if kept.get("checks") else None


def _keep_list(c, ck: tuple, got: dict | None, mem: dict | None = None) -> None:
    """One agreed list and what the judge said of it. Kept too when its build then failed or the
    comparison ended: the question about the list does not need the build. `mem` counts the lists
    in a row that got no answer of the judge (`_step` stops a comparison whose judge never answers)."""
    if not got:
        return
    if mem is not None and got.get("no_judge"):
        mem["no_judge"], mem["judge_last"] = mem.get("no_judge", 0) + 1, str(got["no_judge"])
    elif mem is not None and got.get("named") is not None:
        mem["no_judge"] = 0
    named = got.get("named")
    c.store.x("INSERT OR REPLACE INTO replay_lists (run_id, case_id, n, checks, added, named, line, why, model, tokens, "
              "judge_tokens, label, source, ts) VALUES (?,?,?,?,?,?,?,?,?,?,?,'',?,?)",
              (ck[2], ck[3], ck[5], json.dumps(got["checks"]), int(got.get("added") or 0),
               None if named is None else int(named), int(got.get("line") or 0),
               str(got.get("why") or "") or (NO_JUDGE + ": " + str(got["no_judge"]) if got.get("no_judge") else ""),
               str(got.get("judge_model") or ""), int(got.get("list_tokens") or 0), int(got.get("judge_tokens") or 0),
               str(got.get("source") or ""), c.clock()))


def set_label(c, P, run_id: str, case_id: str, n, label: str) -> str:
    """The owner's own answer to the judge's question about one list of the sample: yes or no, given
    once. What the judge said shows with it, so it cannot be taken back."""
    migrate(c.store)
    try:
        n = int(n)
    except (TypeError, ValueError):
        raise ValueError("unknown list") from None
    run = c.store.q("SELECT * FROM replay_runs WHERE project_id=? AND run_id=? AND mode='checks'", (P.id, run_id))
    if not run or label not in ("yes", "no"):
        raise ValueError("unknown list")
    if run[0]["state"] == "running":
        raise ValueError("the comparison is still going: its lists are labelled when it has ended")
    row = [r for r in _sample_rows(c.store, {**run[0], "cases": json.loads(run[0]["cases"])})
           if (r["case_id"], r["n"]) == (case_id, n)]
    if not row:
        raise ValueError("unknown list")
    if row[0]["label"]:
        raise ValueError("this list has your answer already; it stands, because the judge's answer showed with it")
    c.store.x("UPDATE replay_lists SET label=? WHERE run_id=? AND case_id=? AND n=?", (label, run_id, case_id, n))
    return f"labelled: a check would {'' if label == 'yes' else 'not '}have failed"


def again(f: dict, g: dict) -> bool:
    """Is g the known fault f? The same file is not enough: a reviewer that rejects everything would
    find every fault of a small sprint."""
    from . import recovery as RC
    if f["file"].lower() != g["file"].lower():
        return False
    a, b = f.get("line"), g.get("line")
    return bool(a and b and abs(int(a) - int(b)) <= NEAR) \
        or RC.jaccard(RC.tokens(f["text"]), RC.tokens(g["text"])) >= WORDS


def judge(mode: str, kind: str, faults: list, res: dict) -> bool:
    """Is this answer a good one? By rule, not by a model."""
    found = _code_faults(res)
    if mode != "review":                       # a fault without a file ("it was never written") counts too
        return not found and not any(f.get("severity") in ("blocker", "major") and not f.get("file") and
                                     f.get("kind") not in ("evidence", "paperwork") for f in res.get("findings") or [])
    if kind == "clean":
        return res["verdict"] == "APPROVED"
    return res["verdict"] == "CHANGES_REQUIRED" and any(
        again(f, g) for f in faults for g in found)


def _take(c, P, run: dict, ck: tuple, mem: dict, work=None, **kw) -> None:
    sid = c._replay_calls[ck]
    try:
        got = MC.of(c).get(ck, work or (lambda: None), **kw)
    except MC.Pending:
        raise
    except Exception as e:                                        # noqa: BLE001 (router or model)
        c._replay_calls.pop(ck, None)
        c._end_review_binding(P, sid, "error")
        return _failed(c, P, ck, mem, e)
    MC.of(c).done(ck)
    c._replay_calls.pop(ck, None)
    c._end_review_binding(P, sid, "done")
    mem["built"].pop(ck, None)
    mem["bad"][ck[4]] = 0
    if mem["again"]:
        mem["again"], mem["out"] = 0.0, 0
        c.store.x("UPDATE replay_runs SET note='' WHERE run_id=?", (run["run_id"],))
    case = c.store.q("SELECT kind, faults FROM replay_cases WHERE case_id=?", (ck[3],))[0]
    _keep_list(c, ck, got.get("list"), mem)
    _write(c, ck, good=judge(run["mode"], case["kind"], json.loads(case["faults"]), got["res"]),
           verdict=got["res"]["verdict"], model=str(got["meta"].get("served_model") or ""), seconds=got["seconds"],
           tokens=int((got["meta"].get("usage") or {}).get("total_tokens") or 0))


def _failed(c, P, ck: tuple, mem: dict, e: Exception, asked: bool = True) -> None:
    if isinstance(e, Stopped):           # the comparison ended under it: nobody's failure
        return
    why = f"{type(e).__name__}: {e}"[:200]
    if isinstance(e, Unfit):
        run = running(c.store, P)
        if run and ck[3] in run["cases"]:
            c.store.x("UPDATE replay_runs SET cases=? WHERE run_id=?",
                      (json.dumps([x for x in run["cases"] if x != ck[3]]), ck[2]))
            c.store.x("DELETE FROM replay_results WHERE run_id=? AND case_id=?", (ck[2], ck[3]))
            c.store.x("DELETE FROM replay_lists WHERE run_id=? AND case_id=?", (ck[2], ck[3]))
            for k in [k for k in mem["built"] if k[3] == ck[3] and k not in c.__dict__.get("_replay_calls", {})]:
                mem["built"].pop(k)
            c.store.event(P.id, "", "replay_case_left_out", detail={"run_id": ck[2], "case": ck[3], "why": str(e)[:200]})
            if len(run["cases"]) - 1 < MIN_CASES:                 # the rest would be paid for and say nothing
                _end(c, P, running(c.store, P), "stopped",
                     f"only {len(run['cases']) - 1} cases can be built in one answer; {MIN_CASES} are needed")
        return
    if isinstance(e, FoundryError) and not isinstance(e, FoundryDenied) and not re.search(
            r"HTTP \d|timed? ?out" if asked else r"HTTP \d", why, re.I):
        # the router itself does not answer (a restart): nobody's answer either
        mem["again"], mem["last"], mem["out"] = c.clock() + OUT_S, why, mem["out"] + 1
        c.store.x("UPDATE replay_runs SET note=? WHERE run_id=?", (f"it waits: {why}", ck[2]))
        return
    if isinstance(e, FoundryDenied) and e.category not in ("config", "auth"):    # a limit: nobody's answer
        mem["again"] = c.clock() + max(60.0, float(e.retry_after or 600))
        if e.category == "route":                                 # a model that is gone never comes back by waiting
            mem["last"], mem["out"] = why, mem["out"] + 1
        c.store.x("UPDATE replay_runs SET note=? WHERE run_id=?", (f"it waits: {why}", ck[2]))
        return
    mem["bad"][ck[4]], mem["last"] = mem["bad"][ck[4]] + 1, why
    n = mem["tries"][ck] = mem["tries"].get(ck, 0) + 1
    if n >= TRIES:
        _keep_list(c, ck, _list_of(mem["built"].pop(ck, None) or {}), mem)
        _write(c, ck, error=why)


def _write(c, ck: tuple, good: bool = False, verdict: str = "", model: str = "", tokens: int = 0, seconds: float = 0.0,
           error: str = "") -> None:
    c.store.x("INSERT OR REPLACE INTO replay_results (run_id, case_id, side, n, good, verdict, model, tokens, seconds, "
              "error, ts) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
              (*ck[2:], int(good), verdict, model, tokens, seconds, error, c.clock()))


# --------------------------------------------------------------------- the answer

def _share(rows: list) -> dict:
    """{case: share of its answers that were good}."""
    by: dict = {}
    for r in rows:
        by.setdefault(r["case_id"], []).append(r["good"])
    return {k: sum(v) / len(v) for k, v in by.items()}


def result(store, run: dict) -> dict:
    """{now, new, of, diff, margin, says, fault: {...}, clean: {...}, errors, tokens, each, models, list}. A
    share is the mean over the cases that both sides answered; `each` is the tokens of one answer."""
    rows = store.q("SELECT r.*, k.kind FROM replay_results r JOIN replay_cases k ON k.case_id = r.case_id "
                   "WHERE r.run_id=?", (run["run_id"],))
    ok = [r for r in rows if not r["error"]]

    def compare(rs: list) -> dict:
        a, b = (_share([r for r in rs if r["side"] == s]) for s in SIDES)
        both = sorted(set(a) & set(b))
        if not both:
            return {"of": 0}
        d = [b[k] - a[k] for k in both]
        mean = sum(d) / len(d)
        spread = sum((x - mean) ** 2 for x in d) / max(1, len(d) - 1)
        return {"of": len(both), "now": round(100 * sum(a[k] for k in both) / len(both), 1),
                "new": round(100 * sum(b[k] for k in both) / len(both), 1), "diff": round(100 * mean, 1),
                # never below one case: a handful of equal answers is no proof
                "margin": round(100 * max(2 * math.sqrt(spread / len(d)), 1 / len(d)), 1)}
    out = compare(ok)
    out["says"] = "too few cases" if out["of"] < MIN_CASES else "no difference shown" \
        if abs(out["diff"]) <= out["margin"] else "better" if out["diff"] > 0 else "worse"
    if run["mode"] == "review":
        out.update({k: compare([r for r in ok if r["kind"] == k]) for k in KINDS})
    if run["mode"] == "checks":
        out["list"] = _lists(store, run)
    out["errors"] = {s: sum(1 for r in rows if r["error"] and r["side"] == s) for s in SIDES}
    out["tokens"] = {s: sum(r["tokens"] for r in ok if r["side"] == s) for s in SIDES}
    out["each"] = {s: round(out["tokens"][s] / max(1, sum(1 for r in ok if r["side"] == s))) for s in SIDES}
    out["models"] = {s: sorted({r["model"] for r in ok if r["side"] == s and r["model"]})[:5] for s in SIDES}
    out["answers"] = [len(rows), len(run["cases"]) * run["times"] * 2]
    return out


def _sample_rows(store, run: dict) -> list:
    """The judged lists the owner is asked about: up to SAMPLE of the run's own cases, the same ones
    every time, in an order that says nothing of the judge's answer."""
    rows = store.q("SELECT l.*, k.task_id, k.faults FROM replay_lists l JOIN replay_cases k ON k.case_id = l.case_id "
                   "WHERE l.run_id=? AND l.named IS NOT NULL", (run["run_id"],))
    rows = [r for r in rows if r["case_id"] in run["cases"]]
    rows.sort(key=lambda r: hashlib.sha1(f"{r['run_id']}{r['case_id']}{r['n']}".encode()).hexdigest())
    return rows[:SAMPLE]


def _lists(store, run: dict) -> dict:
    """{lists, lines, added, tokens, judge_tokens, from_plan, judged, of, no_judge, labelled, need, enough} and,
    once the owner has given `need` labels, {named, margin, agree}. `named` is the mean over the fault
    cases of the share of each case's lists that the judge says name the fault, with twice its standard
    error; `agree` is how many of the owner's labels the judge's answer equals. Before the labels the
    judge's share is not said: a label given after it would follow it."""
    rows = store.q("SELECT case_id, n, checks, added, named, label, tokens, judge_tokens, source, why FROM replay_lists "
                   "WHERE run_id=?", (run["run_id"],))
    rows = [r for r in rows if r["case_id"] in run["cases"]]
    judged = [r for r in rows if r["named"] is not None]
    out = {"lists": len(rows), "tokens": sum(r["tokens"] or 0 for r in rows),
           "judge_tokens": sum(r["judge_tokens"] or 0 for r in rows),
           "from_plan": sum(1 for r in rows if r["source"] == "plan"), "judged": len(judged),
           "of": len({r["case_id"] for r in judged}),
           "no_judge": sum(1 for r in rows if r["named"] is None and str(r["why"] or "").startswith(NO_JUDGE))}
    if rows:
        out["lines"] = round(sum(len(json.loads(r["checks"])) for r in rows) / len(rows), 1)
        out["added"] = round(sum(r["added"] or 0 for r in rows) / len(rows), 1)
    asked = _sample_rows(store, run)
    marked = [r for r in asked if r["label"] in ("yes", "no")]
    out.update(labelled=len(marked), need=min(LABELS_MIN, len(asked)))
    out["enough"] = bool(asked) and len(marked) >= out["need"] and run.get("state") != "running"
    if not out["enough"]:
        return out
    by: dict = {}
    for r in judged:
        by.setdefault(r["case_id"], []).append(r["named"])
    share = [sum(v) / len(v) for v in by.values()]
    mean = sum(share) / len(share)
    spread = sum((x - mean) ** 2 for x in share) / max(1, len(share) - 1)
    out.update(named=round(100 * mean, 1), margin=round(100 * max(2 * math.sqrt(spread / len(share)), 1 / len(share)), 1),
               agree=sum(1 for r in marked if bool(r["named"]) == (r["label"] == "yes")))
    return out


def sample(store, run: dict) -> dict:
    """{left, next: [...], done: [...]}: the lists the owner labels, after the run. `next` are the
    first SHOWN without a label, with what the judge was given and nothing of its answer; `done` are
    the labelled ones with the judge's answer beside the owner's."""
    rows = _sample_rows(store, run)
    todo = [r for r in rows if r["label"] not in ("yes", "no")]
    out = {"left": len(todo), "next": [], "done": []}
    for r in todo[:SHOWN]:
        out["next"].append({"case_id": r["case_id"], "n": r["n"], "task_id": r["task_id"],
                            "checks": json.loads(r["checks"]), "faults": fault_lines(json.loads(r["faults"]))})
    for r in rows:
        if r["label"] in ("yes", "no"):
            checks, line = json.loads(r["checks"]), int(r["line"] or 0)
            out["done"].append({"case_id": r["case_id"], "n": r["n"], "task_id": r["task_id"], "label": r["label"],
                                "named": bool(r["named"]), "line": line, "why": str(r["why"] or "")[:400],
                                "check": checks[line - 1] if 0 < line <= len(checks) else ""})
    return out


def _notice(c, P) -> None:
    """The models of the project's reviewer or builder changed, and no comparison was made since the
    last ones were seen: said once."""
    mem, now = c.__dict__.setdefault("_replay_seen", {}), c.clock()
    if now < mem.get(P.id, 0) or not c.store.q("SELECT 1 FROM replay_cases WHERE project_id=? LIMIT 1", (P.id,)):
        return
    mem[P.id] = now + NOTICE_EVERY_S
    from .modelwatch import persona_routes
    seen = json.loads(c.store.meta(f"replay_routes:{P.id}") or "{}")
    new = {}
    for role in ("reviewer", "implementer"):
        who = P.profile.persona(role)
        routes = [f"{r['backend']}/{r['model']}" for r in persona_routes(c, P, who)]
        if routes:
            new[role] = [who, *routes]
    changed = [r for r in new if r in seen and seen[r] != new[r]]
    if {**seen, **new} != seen:
        c.store.set_meta(f"replay_routes:{P.id}", json.dumps({**seen, **new}))
    ran = c.store.q("SELECT 1 FROM replay_runs WHERE project_id=? AND state='done' AND ended > ?", (P.id, now - 86400))
    if changed and not ran:
        c.store.event(P.id, "", "operator_notice", detail={
            "kind": "replay_not_run", "alert_class": "watch",
            "title": f"{P.id}: another {' and '.join(changed)}, not compared with the replay set",
            "text": "; ".join(f"{r}: {' > '.join(seen[r])} became {' > '.join(new[r])}" for r in changed)
                    + ". To know whether that is better: Automation -> Quality, Replay set. Keep the persona as it was "
                      "under another name to compare the two."})


def status(c, P) -> dict:
    """The heartbeat's `replay` block of a project."""
    if not on(P):
        return {"on": False}
    migrate(c.store)
    d = _todo(c.store, P)
    cases = c.store.q("SELECT case_id, task_id, sha, kind, faults, title, chars, state FROM replay_cases "
                      "WHERE project_id=? ORDER BY kind DESC, ts DESC LIMIT 100", (P.id,))
    for x in cases:
        x["faults"] = [f"{f['file']}: {f['text']}"[:200] for f in json.loads(x["faults"])[:2]]
    runs = []
    for r in c.store.q("SELECT * FROM replay_runs WHERE project_id=? ORDER BY started DESC LIMIT 8", (P.id,)):
        r.update({k: json.loads(r[k]) for k in ("now_side", "new_side", "cases")})
        runs.append({**{k: r[k] for k in ("run_id", "mode", "now_side", "new_side", "grader", "times", "state", "note",
                                          "started", "ended")}, "cases": len(r["cases"]), "result": result(c.store, r)})
        if r["mode"] == "checks" and r["state"] != "running":
            got = sample(c.store, r)
            # every one that has lists left for a label; of those all labelled, the newest few
            if got["left"] or (got["done"] and sum(1 for x in runs if "sample" in x and not x["sample"]["left"]) < SAMPLED):
                runs[-1]["sample"] = got
    texts = getattr(P.adapter, "rule_texts", None)
    rules = [w for w in RULES if callable(texts) and texts(w)]
    return {"on": True, "collecting": len(d.get("todo") or []), "left_out": int(d.get("left_out") or 0),
            "times": _num(P, "replay_runs", 1, 10), "cases": cases, "runs": runs, "rules": rules, "modes": list(MODES),
            "personas": {r: P.profile.persona(r) for r in ("reviewer", "implementer")}}
