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
side that finds it, so a small loss on the clean cases needs a look. Two questions can be asked, each case several times for each side:

- `review`: does the reviewer reject the commit and name the known fault (its file, and its place or its words),
  and does it approve the clean ones?
- `build`: one call writes the sprint's files from its plan and the game's rules (no tools, no tests),
  and the project's reviewer judges the result. How many come back without a blocker or major fault in
  code? The sides may differ in the persona or in the rules (`rules_file`).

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
MODES = ("review", "build")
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
    sides = [{"persona": str(s.get("persona") or "").strip()[:120] or own,
              **({"rules": str(s.get("rules") or "full")} if mode == "build" else {})} for s in (now, new)]
    if sides[0] == sides[1]:
        raise ValueError("both sides are the same")
    rows = c.store.q("SELECT case_id, kind FROM replay_cases WHERE project_id=? AND state='on' ORDER BY ts, case_id",
                     (P.id,))
    if mode == "build":
        texts = getattr(P.adapter, "rule_texts", None)
        for s in sides:
            if s["rules"] not in RULES or not callable(texts) or not texts(s["rules"]):
                raise ValueError(f"this project has no {s['rules']!r} rules to build with")
    if len(rows) < MIN_CASES:
        raise ValueError(f"the replay set has {len(rows)} cases; collect at least {MIN_CASES}")
    rid = f"replay-{int(c.clock())}"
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
    bad = max(SIDES, key=lambda s: mem["bad"][s])
    if mem["bad"][bad] >= STOP_ERRORS or mem["out"] >= OUT_MOST:
        return _end(c, P, run, "stopped", f"{mem['out']} times in a row there was no answer; the last: {mem.get('last')}"
                    if mem["out"] >= OUT_MOST else
                    f"{mem['bad'][bad]} calls of {run[bad + '_side']['persona']} ({bad}) in a row failed; the last: "
                    f"{mem.get('last')}")
    run = running(c.store, P)                                     # a case may have been left out
    if not run:
        return
    done = {(r["case_id"], r["side"], r["n"]) for r in c.store.q(
        "SELECT case_id, side, n FROM replay_results WHERE run_id=?", (rid,))}
    # side by side and round by round: whatever changes during the hours changes for both
    todo = [(cid, side, n) for n in range(run["times"]) for cid in run["cases"] for side in SIDES
            if (cid, side, n) not in done]
    if not todo:
        return _end(c, P, run, "done")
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
    prep = {"persona": who["persona"], "rsid": sid, "words": review_rule.words(P), "max_tokens": _tokens(P),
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


def _build_work(c, P, run: dict, case: dict, who: dict, sid: str, kept: dict):
    """`kept` holds the finished build: when only its review fails, only that is asked again."""
    from . import review_rule
    from .engine import Coordinator
    spec, _from, _notes = c._reviewed_spec(P, case["task_id"], case["sha"])
    rules, base, ws = P.adapter.rule_texts(who["rules"]), case["base"], P.ws
    words, tokens, grader, foundry = review_rule.words(P), _tokens(P), run["grader"], P.foundry

    def build() -> None:
        files = {f["path"]: ws.show_at(base, f["path"]) or "" for f in ws.diff_files(base, case["sha"])
                 if not f.get("binary") and not paper(f["path"])}
        if sum(map(len, files.values())) > SOURCE_MAX:
            raise Unfit("the sprint's files are too big for one answer")
        raw, meta = foundry.chat(who["persona"], [
            {"role": "system", "content": BUILD},
            {"role": "user", "content": "# Rules\n\n" + rules + "\n\n# The sprint\n\n" + spec.spec
             + "\n\nFiles it may change: " + ", ".join(spec.scope) + "\n\n# The files now\n\n" + "\n\n".join(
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
        if not kept:
            build()
            kept["seconds"] = time.monotonic() - t0
            t0 = time.monotonic()
        text, m2, err = Coordinator._review_call(P, {"persona": grader, "rsid": sid, "words": words, "max_tokens": tokens,
                                                     "packet": kept["packet"]})
        if err is not None:
            raise err
        res = R.validate(text, project_id=P.id, task_id=case["task_id"], head_sha=kept["head"], scope=[])
        use = [int(((x or {}).get("usage") or {}).get("total_tokens") or 0) for x in (kept["meta"], m2)]
        return {"res": res, "meta": {**kept["meta"], "usage": {"total_tokens": sum(use)}},
                "seconds": kept["seconds"] + time.monotonic() - t0}
    return work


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
    if mode == "build":                        # a fault without a file ("it was never written") counts too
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
    _write(c, ck, good=judge(run["mode"], case["kind"], json.loads(case["faults"]), got["res"]),
           verdict=got["res"]["verdict"], model=str(got["meta"].get("served_model") or ""), seconds=got["seconds"],
           tokens=int((got["meta"].get("usage") or {}).get("total_tokens") or 0))


def _failed(c, P, ck: tuple, mem: dict, e: Exception, asked: bool = True) -> None:
    why = f"{type(e).__name__}: {e}"[:200]
    if isinstance(e, Unfit):
        run = running(c.store, P)
        if run and ck[3] in run["cases"]:
            c.store.x("UPDATE replay_runs SET cases=? WHERE run_id=?",
                      (json.dumps([x for x in run["cases"] if x != ck[3]]), ck[2]))
            c.store.x("DELETE FROM replay_results WHERE run_id=? AND case_id=?", (ck[2], ck[3]))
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
        mem["built"].pop(ck, None)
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
    """{now, new, of, diff, margin, says, fault: {...}, clean: {...}, errors, tokens, models}. A share is
    the mean over the cases that both sides answered."""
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
    out["errors"] = {s: sum(1 for r in rows if r["error"] and r["side"] == s) for s in SIDES}
    out["tokens"] = {s: sum(r["tokens"] for r in ok if r["side"] == s) for s in SIDES}
    out["models"] = {s: sorted({r["model"] for r in ok if r["side"] == s and r["model"]})[:5] for s in SIDES}
    out["answers"] = [len(rows), len(run["cases"]) * run["times"] * 2]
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
    texts = getattr(P.adapter, "rule_texts", None)
    rules = [w for w in RULES if callable(texts) and texts(w)]
    return {"on": True, "collecting": len(d.get("todo") or []), "left_out": int(d.get("left_out") or 0),
            "times": _num(P, "replay_runs", 1, 10), "cases": cases, "runs": runs, "rules": rules,
            "personas": {r: P.profile.persona(r) for r in ("reviewer", "implementer")}}
