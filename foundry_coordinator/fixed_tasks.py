"""Fixed test tasks: does a help really help? ([automation] fixed_tasks, v0.181.434)

Small steps of this game's own past that a fast test decides, cut by rule and proved without a model:
at the start the deciding tests fail, with the real code they pass, each twice the same. A local persona
does each of them several times, with and without the help in question, and the share it solves is
compared. The cutting, the copies and the tests are the adapter's (`fixed_tasks()`).

- A session works in a small copy: one commit, no history, no plan, no note. It may read and change
  files there and run the one test command. It is judged in a fresh copy with our own test files.
- **A sprint always goes first.** A try starts only while nobody needs the local model, and ends at
  once when a sprint asks for it (`wanted`). Such a try, and one that a usage stop, a restart or a broken
  server ended, is *interrupted*: never "not solved". A try that reached outside its folder is *void*.
  Both are made again in the same place of the same round, and counted for each side.
- **First the model against itself.** Only when two equal sides come out equal may they be compared, and
  the tasks that were never or always solved are left out before that.
- No figure of a comparison is shown before its end: nobody can stop at a lucky moment.
- The sprints the tasks are cut from serve neither as worked examples nor as training data (`sprints`).

Nothing starts by itself and no result switches anything. The words of the tasks and the results are for
admins: they go into no log, event or alert. Two projects never try at the same time."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import time
import uuid

import foundry_platform

from . import model_calls as MC
from . import session_grades as SG
from . import states as S
from .adapters.foundry import FoundryError

SETTING = "fixed_tasks"
# the owner's two answers, each in this one place:
WHILE_PAUSED = True                       # tries may run while the project is paused
APART = True                              # the tasks' sprints are no worked example and no training data

# the model against itself; without and with a worked example; without and with "checks first" (_agree)
KINDS = ("itself", "examples", "checks")
SIDES = ("now", "new")
HOLDER = "FIXED-TASKS"                    # who holds the local model's unit while a try runs
# the one mark of a try: its work's name at the router (client_auth.private), its session's title, its folder
# and the one commit in it all begin so; no dataset takes what has it (foundry_training/fixed_sprints.py)
TASK = "FIXED-TASK-"
RUN = "fixed-"
MIN_TASKS = 12                            # fewer say nothing
EACH = 2                                  # tasks from one sprint
VOIDS = 3                                 # void tries of one task: it is set aside, for both sides
VOID_ROW = 6                              # void tries in a row, of more than one task: the comparison ends
STOP_BAD = 6                              # tries in a row that the surroundings ended
AGAIN = 2                                 # the model against itself, at most so often with the same conditions
NEED_DISK, NEED_MEM = 2 * 2 ** 30, 4 * 2 ** 30
WAIT_S = 0.0                              # a tick never waits for a thread (the tests do)
LOOK_S, BAD_S, USAGE_S = 15.0, 60.0, 600.0       # between two looks; after a broken try; after a usage stop
QUIET_S = 300.0                           # a server or a turn that says nothing so long is broken
COMPACT_S = 180.0                         # a session that only tidied its context: it is asked to go on
ASKS = 20                                 # questions of one try that are turned down
TEXTS = 90_000                            # characters of task texts one heartbeat carries
SHOWN = 10
PACE = 10                                 # finished tries before a pace is said
TIMES = (3, 5)                            # tries for each side whose hours the page says
TOOLS = frozenset(("read", "list", "glob", "grep", "edit", "write", "patch", "multiedit", "apply_patch",
                   "todowrite", "todoread", "bash", "invalid"))
FULL = re.compile(r"ContextOverflowError|Compaction exhausted|context (?:window )?(?:exceeded|overflow)|"
                  r"exceeds the available context size", re.I)

SCHEMA = """
CREATE TABLE IF NOT EXISTS fixed_tasks (
  project_id TEXT, task_key TEXT, sprint TEXT, kind TEXT, title TEXT, text TEXT, data TEXT, version TEXT,
  state TEXT, why TEXT, ts REAL, PRIMARY KEY (project_id, task_key));
CREATE TABLE IF NOT EXISTS fixed_runs (
  run_id TEXT PRIMARY KEY, project_id TEXT, kind TEXT, persona TEXT, backend TEXT, model TEXT, times INTEGER,
  minutes INTEGER, attempts INTEGER, tasks TEXT, asked TEXT, examples TEXT, state TEXT, note TEXT,
  by_who TEXT, started REAL, ended REAL);
CREATE TABLE IF NOT EXISTS fixed_tries (
  try_id TEXT PRIMARY KEY, run_id TEXT, project_id TEXT, task_key TEXT, side TEXT, n INTEGER, state TEXT,
  why TEXT, session_id TEXT, attempts INTEGER, tokens INTEGER, worked REAL, started REAL, ended REAL);
"""
# a task: on | off (left out by the owner) | out (no task, or set aside by rule)
# a comparison: preparing | running | paused | done | stopped
# a try: running | solved | failed | interrupted | void


def on(P) -> bool:
    from .automation import get
    return bool(get(P, SETTING))


def _num(P, key: str, low: int, high: int) -> int:
    from .automation import get
    try:
        return max(low, min(high, int(get(P, key))))
    except (KeyError, TypeError, ValueError):
        return low


def limits(P) -> dict:
    return {"count": _num(P, "fixed_tasks_count", MIN_TASKS, 100), "times": _num(P, "fixed_tasks_times", 1, 10),
            "minutes": _num(P, "fixed_tasks_minutes", 5, 180), "attempts": _num(P, "fixed_tasks_attempts", 1, 5)}


def migrate(store) -> None:
    if not getattr(store, "_fixed_ready", False):
        for stmt in SCHEMA.split(";"):
            if stmt.strip():
                store.x(stmt)
        store._fixed_ready = True


def _has(q) -> bool:
    return bool(q("SELECT 1 AS n FROM sqlite_master WHERE type='table' AND name='fixed_tasks'", ()))


def sprints(q, project: str) -> frozenset:
    """The sprints whose work is a test task: **the one place that names them**. The worked examples, the
    sessions' search and the training exports leave them out, for good, also while the setting is off:
    a model that saw the answer cannot be tested with the question any more."""
    if not APART or not _has(q):
        return frozenset()
    return frozenset(r["sprint"] for r in q(
        "SELECT DISTINCT sprint FROM fixed_tasks WHERE project_id=? AND state != 'out'", (project,)))


def _game(P):
    fn = getattr(P.adapter, "fixed_tasks", None)
    return fn() if callable(fn) else None


def _st(c) -> dict:
    return c.__dict__.setdefault("_fixed", {
        "on": {}, "try": None, "again": 0.0, "wait": "", "bad": 0, "looking": {}, "prepare": {}, "swept": False,
        "trash": [], "last": ""})


def _top(c) -> str:
    return os.path.join(str(c.state_dir), "fixed-tasks")


# --------------------------------------------------------------------------- the tasks

TEXT = """You work in a small copy of a game: one step of it is missing, and its tests are there already. The \
copy has no history and no documents, and nobody answers questions.

# {title}
{goal}
These tests fail now. They must pass when you are done:
{tests}

The tests that pass now must still pass. Run the tests with this command; it is the only one that is allowed here:

    {command}

Change only code under `src`. A change to a test file counts for nothing. Stay in this folder. When the tests \
pass, stop, and say in one sentence what you changed.
"""


def text_of(x: dict, command: str) -> str:
    goal = str(x.get("goal") or "").strip()
    return TEXT.format(title=x["title"] or "The missing step", tests="\n".join(f"- {t}" for t in x["decide"]),
                       goal=f"\n{goal}\n" if goal and goal != x["title"] else "", command=command)


def _rows(store, pid: str, state: str = "") -> list:
    rows = store.q("SELECT * FROM fixed_tasks WHERE project_id=?" + (" AND state=?" if state else " AND state != 'out'")
                   + " ORDER BY ts, task_key", (pid, *([state] if state else [])))
    return [{**r, "data": json.loads(r["data"] or "{}")} for r in rows]


def _keep_task(c, pid: str, x: dict, state: str, version: str, why: str = "", text: str = "") -> None:
    c.store.x("INSERT OR REPLACE INTO fixed_tasks (project_id, task_key, sprint, kind, title, text, data, version, "
              "state, why, ts) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
              (pid, x["key"], x["sprint"], x["kind"], str(x.get("title") or "")[:200], text,
               json.dumps(x) if state == "on" else "{}", version, state, why[:300], c.clock()))


def collect(c, P) -> str:
    """The owner asked for (more) tasks: they are cut and proved one after the other (`_collect`)."""
    migrate(c.store)
    _must(P)
    if running(c.store, P):
        raise ValueError("a comparison runs; its tasks stay as they are until it has ended")
    want, have = limits(P)["count"], len(_rows(c.store, P.id, "on"))
    if have >= want:
        raise ValueError(f"there are {have} tasks already (fixed_tasks_count is {want})")
    _st(c)["looking"][P.id] = {"todo": None, "left": 0, "bad": 0, "note": ""}
    c.store.set_meta(f"fixed_looking:{P.id}", "1")
    return f"the finished sprints are looked through for {want - have} more task(s)"


def _must(P):
    if not on(P):
        raise ValueError(f"the fixed test tasks are off for this project (Settings, {SETTING})")
    g = _game(P)
    if g is None:
        raise ValueError("this kind of project has no fixed test tasks yet")
    return g


def _looked(c, pid: str, note: str = "") -> None:
    c.store.set_meta(f"fixed_looking:{pid}", "")
    st = _st(c)
    st["looking"].pop(pid, None)
    st["last"] = note


def _collect(c, P) -> None:
    """One step: the list of steps, then one of them proved at a time, each in a thread."""
    st = _st(c)
    d = st["looking"].get(P.id)
    if d is None:
        if not c.store.meta(f"fixed_looking:{P.id}"):
            return
        d = st["looking"][P.id] = {"todo": None, "left": 0, "bad": 0, "note": ""}      # a restart since
    calls, game = MC.of(c), _game(P)
    if d["todo"] is None:
        done = {r["task_id"]: float(r["ts"]) for r in c.store.q(
            "SELECT t.task_id, MAX(x.ts) AS ts FROM tasks t JOIN transitions x ON x.project_id=t.project_id AND "
            "x.task_id=t.task_id AND x.to_state=? WHERE t.project_id=? AND t.state=? GROUP BY t.task_id",
            (S.COMPLETE, P.id, S.COMPLETE))}
        known = [r["task_key"] for r in c.store.q("SELECT task_key FROM fixed_tasks WHERE project_id=?", (P.id,))]
        try:
            d["todo"] = calls.get(("fixed", "look", P.id), lambda: (game.version(), game.candidates(done, known)), WAIT_S)
        except MC.Pending:
            return
        except Exception as e:                                    # noqa: BLE001
            return _looked(c, P.id, f"the finished sprints could not be read: {type(e).__name__}: {e}"[:300])
        calls.done(("fixed", "look", P.id))
    version, todo = d["todo"]
    have = _rows(c.store, P.id)
    if len([r for r in have if r["state"] == "on"]) >= limits(P)["count"] or not todo:
        return _looked(c, P.id, "" if todo else "every finished sprint was looked at")
    x = todo[0]
    if sum(r["sprint"] == x["sprint"] for r in have) >= EACH:
        todo.pop(0)
        return
    key = ("fixed", "prove", P.id, x["key"])
    if not calls.started(key):
        why = _room(c)
        if why or c.bg_checks.running():                          # the processor is the sprints' first
            d["note"] = why or "a sprint's checks run"
            return
        d["note"] = ""
        _dir(c)
    at = os.path.join(_top(c), f"prove-{x['key']}")

    def work():
        full = game.describe(x)
        return {**full, **game.prove(full, at)}
    try:
        got = calls.get(key, work, WAIT_S)
    except MC.Pending:
        return
    except Exception as e:                                        # noqa: BLE001
        todo.pop(0)
        d["left"] += 1
        if type(e).__name__ in ("Bad", "Unended"):                # it is none, and is not looked at again
            d["bad"] = 0
            return _keep_task(c, P.id, x, "out", version, str(e))
        d["bad"] += 1
        if d["bad"] >= STOP_BAD:
            _looked(c, P.id, f"stopped: {d['bad']} steps in a row could not be tried; the last: {type(e).__name__}")
        return
    calls.done(key)
    todo.pop(0)
    d["bad"] = 0
    _keep_task(c, P.id, got, "on", version, text=text_of(got, game.command(got["specs"])))


def set_task(c, P, key: str, state: str) -> str:
    migrate(c.store)
    _must(P)
    r = c.store.q("SELECT state FROM fixed_tasks WHERE project_id=? AND task_key=? AND state != 'out'", (P.id, key))
    if not r or state not in ("on", "off"):
        raise ValueError("unknown task")
    if running(c.store, P):
        raise ValueError("a comparison runs; its tasks stay as they are until it has ended")
    c.store.x("UPDATE fixed_tasks SET state=? WHERE project_id=? AND task_key=?", (state, P.id, key))
    return f"the task is {'in' if state == 'on' else 'left out'}"


# --------------------------------------------------------------------- a comparison

LIVE = ("preparing", "running", "paused")


def _run(r: dict) -> dict:
    return {**r, **{k: json.loads(r[k] or "null") for k in ("tasks", "asked")}}


def running(store, P=None) -> dict | None:
    """The comparison under way, of this project or of any."""
    r = store.q("SELECT * FROM fixed_runs WHERE state IN (?,?,?)" + (" AND project_id=?" if P is not None else "")
                + " ORDER BY started DESC LIMIT 1", (*LIVE, *([P.id] if P is not None else [])))
    return _run(r[0]) if r else None


def _route(P, persona: str) -> dict:
    """The model that serves this persona first, {backend, model, free, why}. ValueError unless it is a
    local one: a comparison never costs money or a subscription by accident."""
    if P.foundry is None:
        raise ValueError("this project runs without the router")
    try:
        a = P.foundry.helper_admission(persona, project=P.id) or {}
    except FoundryError as e:
        raise LookupError(f"the router does not answer: {e}"[:200]) from None
    if not a.get("routes"):                                       # (a router that just started)
        raise LookupError(f"the router names no model for {persona}" + (f": {a['reason']}"[:200] if a.get("reason") else ""))
    r = a["routes"][0]
    if r.get("source") != "local":
        raise ValueError(f"{persona} is not served by the local model"
                         + (f" but by {r.get('backend')}/{r.get('model')}" if r.get("model") else ""))
    left = a.get("streams_free")
    why = str(a.get("reason") or "a usage stop is on")[:200] if a.get("usage_hold") else \
        "the router says the local model is not ready" if r.get("state") not in (None, "admit") else \
        "the local model is at work for somebody else" if left is not None and left <= 0 else ""
    return {"backend": str(r.get("backend") or ""), "model": str(r.get("model") or ""), "why": why}


def _same_conditions(store, P, persona: str, route: dict) -> list:
    """The finished comparisons of the model against itself under the conditions of now, oldest first: same
    persona, model, limits and tasks (one that was set aside by rule since does not matter), and each side
    at least as often as now: fewer tries would have seen less."""
    lim = limits(P)
    out = {r["task_key"] for r in _rows(store, P.id, "out")}
    now = {r["task_key"] for r in _rows(store, P.id, "on")}
    texts = _texts(store, P.id)
    rows = store.q("SELECT * FROM fixed_runs WHERE project_id=? AND kind='itself' AND state='done' AND persona=? AND "
                   "backend=? AND model=? AND minutes=? AND attempts=? AND times>=? ORDER BY started",
                   (P.id, persona, route["backend"], route["model"], lim["minutes"], lim["attempts"], lim["times"]))
    return [r for r in map(_run, rows) if set(r["asked"]) - out == now
            and all(r["asked"][k] == texts.get(k) for k in now)]


def _texts(store, pid: str) -> dict:
    return {r["task_key"]: hashlib.sha256(r["text"].encode()).hexdigest()[:16] for r in _rows(store, pid)}


def may_compare(store, P, persona: str, route: dict) -> tuple:
    """(why a help cannot be compared now or "", the tasks that can tell something)."""
    done = _same_conditions(store, P, persona, route)
    if not done:
        return "first compare the model with itself (again after a change of the persona, its model, the limits or " \
               "the tasks, or with more tries for each side)", []
    last = result(store, done[-1])
    if last["says"] != "same":
        return "the model against itself differed by more than chance" if last["says"] == "differs" \
            else "the model against itself had too few tasks", []
    each = {t["key"]: t for t in last["tasks"]}
    now = [r["task_key"] for r in _rows(store, P.id, "on")]
    good = [k for k in now if k in each and 0 < each[k]["now"] + each[k]["new"] < each[k]["now_of"] + each[k]["new_of"]]
    return (f"too few tasks: {len(good)} of {len(now)} were solved sometimes, at least {MIN_TASKS} are needed"
            if len(good) < MIN_TASKS else ""), good


class Kept(ValueError):
    """A reason that tells how a comparison came out: for the Quality tab, never for the action's answer."""


def _asked_enough(store, done: list) -> str:
    """Why the model is not compared with itself again under these conditions, or ""."""
    if done and result(store, done[-1])["says"] == "same":
        return "the model against itself came out equal already; nothing has changed since"
    return f"the model against itself was asked {len(done)} times under these conditions, which is all: change something " \
           "first" if len(done) >= AGAIN else ""


def start(c, P, kind: str, persona: str, by: str) -> str:
    """Raises ValueError with what is missing."""
    migrate(c.store)
    _must(P)
    if kind not in KINDS:
        raise ValueError(f"kind is one of {', '.join(KINDS)}")
    if running(c.store):
        raise ValueError("a comparison runs already; stop it first")
    if c.store.meta(f"fixed_looking:{P.id}"):
        raise ValueError("the tasks are still being collected")
    persona = str(persona or "").strip()[:120] or P.profile.persona("implementer")
    try:
        route = _route(P, persona)
    except LookupError as e:
        raise ValueError(str(e)) from None
    tasks = [r["task_key"] for r in _rows(c.store, P.id, "on")]
    if len(tasks) < MIN_TASKS:
        raise ValueError(f"there are {len(tasks)} tasks; at least {MIN_TASKS} are needed")
    if kind != "itself":
        why, tasks = may_compare(c.store, P, persona, route)
    else:
        why = _asked_enough(c.store, _same_conditions(c.store, P, persona, route))
    if why:
        if why.startswith("first compare"):
            raise ValueError(why)
        _st(c)["last"] = why                                      # the page says it
        raise Kept(why)
    lim, rid = limits(P), f"{RUN}{int(c.clock())}-{uuid.uuid4().hex[:4]}"
    texts = _texts(c.store, P.id)
    _dir(c)
    c.store.x("INSERT INTO fixed_runs (run_id, project_id, kind, persona, backend, model, times, minutes, attempts, tasks, "
              "asked, examples, state, note, by_who, started, ended) VALUES (?,?,?,?,?,?,?,?,?,?,?,'{}','preparing','',?,?,0)",
              (rid, P.id, kind, persona, route["backend"], route["model"], lim["times"], lim["minutes"], lim["attempts"],
               json.dumps(tasks), json.dumps({k: texts[k] for k in tasks}), by, c.clock()))
    c.store.event(P.id, "", "fixed_tasks_started", detail={"run_id": rid, "kind": kind, "by": by})
    st = _st(c)
    st.update({"again": 0.0, "bad": 0, "wait": "", "last": ""})
    return f"asked: {lim['times']} times for each side"


def pause(c, P, go_on: bool, by: str) -> str:
    migrate(c.store)
    run = running(c.store, P)
    if not run or run["state"] == "preparing" or (run["state"] == "paused") != go_on:
        raise ValueError("no comparison is paused" if go_on else "no comparison is trying")
    c.store.x("UPDATE fixed_runs SET state=? WHERE run_id=?", ("running" if go_on else "paused", run["run_id"]))
    if not go_on:
        _interrupt(c, "paused")
    _st(c)["wait"] = ""
    return "it goes on" if go_on else "paused; the try that was under way is made again later"


def stop(c, P, note: str = "stopped by the owner") -> str:
    migrate(c.store)
    run = running(c.store, P)
    if run:
        _end(c, run, "stopped", note)
        return "the comparison is stopped"
    if c.store.meta(f"fixed_looking:{P.id}"):
        _looked(c, P.id, "stopped")
        return "no more tasks are looked for"
    raise ValueError("nothing runs")


def _end(c, run: dict, state: str, note: str = "") -> None:
    st = _st(c)
    if st["try"] and st["try"]["run_id"] == run["run_id"]:
        _interrupt(c, note or "the comparison ended")
    c.store.x("UPDATE fixed_runs SET state=?, note=?, ended=? WHERE run_id=?",
              (state, note[:300], c.clock(), run["run_id"]))
    st["prepare"].pop(run["run_id"], None)
    st["wait"] = ""
    # (without its figures and its reasons: an event is seen by others than admins)
    c.store.event(run["project_id"], "", "fixed_tasks_ended", detail={"run_id": run["run_id"], "state": state})


# ---- before the first try: the proofs of another test program, and the examples ------------------

def _prepare(c, P, run: dict) -> None:
    st, calls, game = _st(c), MC.of(c), _game(P)
    d = st["prepare"].setdefault(run["run_id"], {"version": "", "proved": False})
    base = ("fixed", "prepare", run["run_id"])
    try:
        if not d["version"]:
            d["version"] = calls.get((*base, "version"), game.version, WAIT_S)
            calls.done((*base, "version"))
        if not d["proved"]:
            old = [r for r in _rows(c.store, P.id, "on") if r["task_key"] in run["tasks"] and r["version"] != d["version"]]
            if old:
                return _prove_again(c, P, run, old[0], d["version"], game)
            d["proved"] = True
        if run["kind"] == "examples":
            rows = [r["data"] for r in _rows(c.store, P.id, "on") if r["task_key"] in run["tasks"]]
            git_path = getattr(P.ws, "mirror", "") or P.profile.workspace
            got = calls.get((*base, "examples"), lambda: _examples(c.store.path, P.id, git_path, rows), WAIT_S)
            calls.done((*base, "examples"))
            tasks = [k for k in run["tasks"] if got.get(k)]
            c.store.x("UPDATE fixed_runs SET examples=?, tasks=? WHERE run_id=?",
                      (json.dumps({k: got[k] for k in tasks}), json.dumps(tasks), run["run_id"]))
            run = {**run, "tasks": tasks}
    except MC.Pending:
        return
    except Exception as e:                                        # noqa: BLE001
        return _end(c, run, "stopped", f"it could not be prepared: {type(e).__name__}: {e}")
    if _enough(c, run):
        c.store.x("UPDATE fixed_runs SET state='running' WHERE run_id=?", (run["run_id"],))


def _enough(c, run: dict) -> bool:
    if len(run["tasks"]) >= MIN_TASKS:
        return True
    _end(c, run, "stopped", f"too few tasks: {len(run['tasks'])} are left" + (
        " that have a worked example" if run["kind"] == "examples" else "") + f", at least {MIN_TASKS} are needed")
    return False


def _prove_again(c, P, run: dict, r: dict, version: str, game) -> None:
    """The test program is another one since: the same tests must still decide."""
    key, x = ("fixed", "prepare", run["run_id"], r["task_key"]), r["data"]
    if not MC.of(c).started(key) and (_room(c) or c.bg_checks.running()):
        return
    at = os.path.join(_top(c), f"prove-{r['task_key']}")
    st, why = _st(c), ""
    if c.clock() < st["again"]:
        return
    try:
        got = MC.of(c).get(key, lambda: game.prove(x, at), WAIT_S)
        MC.of(c).done(key)
        if got["decide"] != x["decide"]:
            why = "with the present test program other tests decide"
    except MC.Pending:
        raise
    except Exception as e:                                        # noqa: BLE001
        if type(e).__name__ != "Bad":                             # it can pass (a full disk, a busy computer): no verdict
            st["bad"] += 1
            st["again"] = c.clock() + BAD_S * st["bad"]
            st["wait"] = f"a task could not be proved with the present test program ({type(e).__name__}); it is tried again"
            if st["bad"] >= STOP_BAD:
                _end(c, run, "stopped", f"a task of {r['sprint']} could not be proved with the present test program, "
                                        f"{STOP_BAD} times in a row: {e}. All tasks stay: start again later, or leave it out")
            return
        why = f"it could not be proved with the present test program: {e}"
    st.update(bad=0, wait="")
    if why:
        c.store.x("UPDATE fixed_tasks SET state='out', why=? WHERE project_id=? AND task_key=?",
                  (why[:300], P.id, r["task_key"]))
        return _drop(c, run, r["task_key"])
    c.store.x("UPDATE fixed_tasks SET version=?, data=? WHERE project_id=? AND task_key=?",
              (version, json.dumps({**x, **got}), P.id, r["task_key"]))


def _drop(c, run: dict, key: str) -> None:
    """One task less, for both sides."""
    run["tasks"] = [k for k in run["tasks"] if k != key]
    c.store.x("UPDATE fixed_runs SET tasks=? WHERE run_id=?", (json.dumps(run["tasks"]), run["run_id"]))
    _enough(c, run)


def _here(text: str) -> str:
    """An example without the commits it names and the command to read them: a try has no history and may not
    run git, so only the side with the example would be sent into a refused command (work_cards.render)."""
    text = re.sub(r"^To read all of it: `git show .*\n", "", text, flags=re.M)
    return re.sub(r" \(put right in `[0-9a-f]+`\)", "", text)


def _examples(db: str, pid: str, git_path: str, rows: list) -> dict:
    """{task: the worked example a session of that day would have got}. Never one of its own sprint or of
    another test task's, and none that finished after the task's start (work_cards.choose)."""
    from . import work_cards as WC
    q = SG.reader(db)
    try:
        git, apart = SG.Git(git_path, timeout=60), sprints(q, pid) | {x["sprint"] for x in rows}
        have = [x for x in WC.cards(q, pid) if x["task"] not in apart]
        for task, done, _graded in WC.todo(q, pid):               # the cards are kept only while their setting is on
            if task not in apart:
                try:
                    x = json.loads(WC.packed(WC.facts(q, git, pid, task, done, WC.grades_of(q, pid, task))))
                except Exception:                                 # noqa: BLE001 (one sprint without a card)
                    continue
                if x.get("task"):
                    have.append(x)
        out = {}
        for x in rows:
            got = WC.choose(have, {"task": x["sprint"], "title": x["title"], "goal": x["goal"], "files": x["plan_files"]},
                            git, x["start"], before=x["at"])
            if got["text"]:
                out[x["key"]] = _here(got["text"])
        return out
    finally:
        q.close()


# ------------------------------------------------------------------ when may a try run

def _room(c) -> str:
    """Why this machine has no room for a copy now ("" = it has)."""
    try:
        if shutil.disk_usage(str(c.state_dir)).free < NEED_DISK:
            return "less than 2 GB are free on this disk"
    except OSError:
        pass
    try:
        import psutil
        if psutil.virtual_memory().available < NEED_MEM:
            return "less than 4 GB of memory are free"
    except ImportError:
        pass
    return ""


def _gpu(resource) -> bool:
    return str(resource).split("#", 1)[0] == "gpu"


def needed(c, backend: str = "", begun: bool = False) -> str:
    """Which work needs the local model now ("" = none): a sprint always goes before a try. `begun`: for a
    try that is under way; a helper finds no free place then and waits."""
    from . import fast_lane
    for lk in c.store.locks():
        if _gpu(lk["resource"]) and lk["task_id"] != HOLDER:
            return f"{lk['task_id']} holds the local model"
    for pid, P in c.projects.items():
        if (c.store.project(pid) or {}).get("paused"):            # nothing of it starts; what it holds counted above
            continue
        for t in c.store.q("SELECT task_id, state, next_action FROM tasks WHERE project_id=? AND state IN ("
                           + ",".join("?" * len(S.ACTIVE)) + ") AND state != ?", (pid, *S.ACTIVE, S.QUEUED)):
            if str(t["next_action"] or "").startswith("waiting for gpu"):
                return f"{t['task_id']} waits for the local model"
            if fast_lane.is_local_primary(P, t["task_id"]) or (
                    t["state"] != S.READY and c._stands_in(P, t).get("local")):
                return f"{t['task_id']} is built by the local model"
    for h in [] if begun else c.store.q("SELECT task_id, backend FROM helper_units WHERE status='running'"):
        if not h["backend"] or h["backend"] == backend:
            return f"a helper of {h['task_id']} may be using the local model"
    return ""


def wanted(c, held: dict | None) -> bool:
    """Somebody needs a unit a try holds: the try ends now, and the unit is free."""
    if not held or held.get("task_id") != HOLDER:
        return False
    try:
        if _st(c)["try"]:
            _interrupt(c, "a sprint needed the local model")
        c.store.release(held["project_id"], HOLDER)               # (also one a stopped coordinator left)
        return True
    except Exception as e:                                        # noqa: BLE001
        c.log(f"fixed test tasks: a try did not give way: {type(e).__name__}")
        return False


def _dir(c) -> str:
    os.makedirs(_top(c), exist_ok=True)
    return _top(c)


def tick(c, P) -> None:
    """One small step for a project whose fixed test tasks are on. Never raises."""
    st = _st(c)
    try:
        if not st["swept"]:
            # the folder is there only while a comparison or a proof is: a restart ended it
            if os.path.isdir(_top(c)):
                _recover(c)
            st["swept"] = True
        if not on(P):
            if st["on"].get(P.id):                                # switched off just now
                _off(c, P.id)
            st["on"][P.id] = False
            _clean(c)
            return
        st["on"][P.id] = True
        migrate(c.store)
        if _clean(c):
            return
        _collect(c, P)
        run = running(c.store, P)
        if run is None:
            return
        if run["state"] == "preparing":
            return _prepare(c, P, run)
        if run["state"] == "running":
            _go(c, P, run)
    except Exception as e:                                        # noqa: BLE001
        # (its type only: the words of a task or a path may be in the rest)
        c.log(f"{P.id}: fixed test tasks: {type(e).__name__} in {_where(e)}")


def rest(c, P) -> None:
    """Another computer holds the project now: a try under way here ends, and its folder goes. Never raises."""
    st = c.__dict__.get("_fixed")
    try:
        if st and st["try"] and st["try"]["pid"] == P.id:
            _interrupt(c, "another computer took the project over")
        if st and (st["trash"] or MC.of(c).has("fixed-clean")):
            _clean(c)
    except Exception as e:                                        # noqa: BLE001
        c.log(f"{P.id}: fixed test tasks: {type(e).__name__} in {_where(e)}")


def _where(e: BaseException) -> str:
    tb, out = e.__traceback__, "?"
    while tb is not None:
        if tb.tb_frame.f_code.co_filename == __file__:
            out = f"{tb.tb_frame.f_code.co_name}:{tb.tb_lineno}"
        tb = tb.tb_next
    return out


def _off(c, pid: str) -> None:
    c.store.set_meta(f"fixed_looking:{pid}", "")
    _st(c)["looking"].pop(pid, None)
    for r in c.store.q("SELECT * FROM fixed_runs WHERE project_id=? AND state IN (?,?,?)", (pid, *LIVE)):
        _end(c, _run(r), "stopped", "the fixed test tasks were switched off")


def _recover(c) -> None:
    """After a restart: a try that was under way starts again from nothing."""
    migrate(c.store)
    top = _top(c)
    for r in c.store.q("SELECT * FROM fixed_tries WHERE state='running'"):
        P = c.projects.get(r["project_id"])
        at = os.path.join(top, _name(r["try_id"]))
        if P is not None and r["session_id"]:
            _hush(P, r["session_id"], at)
        c.store.x("UPDATE fixed_tries SET state='interrupted', why='the coordinator was started again', ended=? WHERE "
                  "try_id=?", (c.clock(), r["try_id"]))
    for lk in c.store.locks():
        if lk["task_id"] == HOLDER:
            c.store.release(lk["project_id"], HOLDER)
    for pid, P in c.projects.items():
        if not on(P):
            _off(c, pid)
    for r in c.store.q("SELECT * FROM fixed_runs WHERE state IN (?,?,?)", LIVE):
        if r["project_id"] not in c.projects:
            _end(c, _run(r), "stopped", "its project is gone")
    for name in os.listdir(top):
        _st(c)["trash"].append((_pid_of(c, name), os.path.join(top, name)))


def _name(try_id: str) -> str:
    """What a try is called everywhere outside our own tables."""
    return TASK + try_id[len(RUN):]


def _pid_of(c, name: str) -> str:
    r = c.store.q("SELECT project_id FROM fixed_tries WHERE try_id=?", (RUN + name[len(TASK):],))
    return r[0]["project_id"] if r else ""


def _hush(P, sid: str, at: str) -> None:
    """The session asks nothing more: the coding server and the router are told."""
    for fn in (lambda: P.client.abort(sid, directory=at), lambda: P.foundry is not None and P.foundry.end(sid, "aborted")):
        try:
            fn()
        except Exception:                                         # noqa: BLE001 (it is gone already)
            pass


def _clean(c) -> bool:
    """Removes the folders that are done with, in a thread. True while that runs: nothing starts."""
    st, calls, key = _st(c), MC.of(c), ("fixed-clean", "all")
    if calls.has(*key):
        try:
            left = calls.get(key, None)
            calls.done(key)
        except MC.Pending:
            return True
        except Exception:                                         # noqa: BLE001
            left = []
        st["trash"] += [x for x in left if os.path.lexists(x[1])]
        st["tidy"] = c.clock() + (LOOK_S if left else 0)
        return bool(left)
    if not st["trash"]:
        if st["swept"] and not st["try"] and os.path.isdir(_top(c)) and not calls.running("fixed") \
                and not running(c.store):
            try:
                os.rmdir(_top(c))                                 # nothing of it is left on the disk
            except OSError:
                st["trash"] = [("", os.path.join(_top(c), n)) for n in os.listdir(_top(c))]
        return False
    if calls.running("fixed") or c.clock() < st.get("tidy", 0):
        return True                                               # a thread still writes there
    todo, st["trash"] = st["trash"], []
    told = [(c.projects[p].client if p in c.projects else None, p, at) for p, at in todo]

    def work():
        from .projects.roblox.fixed_tasks import remove
        left = []
        for client, pid, at in told:
            drop = getattr(client, "dispose", None)
            if callable(drop) and os.path.isdir(at):
                try:
                    drop(at)                                      # its instance on the coding server
                except Exception:                                 # noqa: BLE001
                    pass
            if not remove(at):
                left.append((pid, at))
        return left
    try:
        calls.get(key, work, WAIT_S)
    except MC.Pending:
        pass
    return True


# --------------------------------------------------------------------------- one try

def order(run: dict) -> list:
    """[(task, side, n)]: round by round, both sides of a task one after the other, each side first as often."""
    return [(key, side, n) for n in range(run["times"]) for i, key in enumerate(run["tasks"])
            for side in (SIDES if (n + i) % 2 == 0 else SIDES[::-1])]


def _go(c, P, run: dict) -> None:
    st = _st(c)
    if st["try"]:
        return _step(c, P, run, st["try"])
    if st["bad"] >= STOP_BAD:
        return _end(c, run, "stopped", f"{st['bad']} tries in a row were broken off; the last: {st['last']}")
    done = {(r["task_key"], r["side"], r["n"]) for r in c.store.q(
        "SELECT task_key, side, n FROM fixed_tries WHERE run_id=? AND state IN ('solved','failed')", (run["run_id"],))}
    todo = next((x for x in order(run) if x not in done), None)
    if todo is None:
        return _end(c, run, "done")
    if c.clock() < st["again"]:
        return
    st["again"] = c.clock() + LOOK_S
    try:
        r = _route(P, run["persona"])
    except LookupError as e:
        st["wait"] = str(e)
        return
    except ValueError as e:
        return _end(c, run, "stopped", str(e))
    if (r["backend"], r["model"]) != (run["backend"], run["model"]):
        return _end(c, run, "stopped", f"{run['persona']} is served by another model now: {r['backend']}/{r['model']}")
    st["wait"] = ("the project is paused" if not WHILE_PAUSED and (c.store.project(P.id) or {}).get("paused") else "") \
        or needed(c, run["backend"]) or r["why"] or _room(c)
    if st["wait"]:
        return
    from .tracks.resources import pick_unit
    held = c.store.acquire([pick_unit(c.store, P, HOLDER, "gpu")], P.id, HOLDER)
    if held:
        st["wait"] = f"{held['task_id']} holds the local model"
        return
    key, side, n = todo
    tid = RUN + uuid.uuid4().hex[:12]
    c.store.x("INSERT INTO fixed_tries (try_id, run_id, project_id, task_key, side, n, state, why, session_id, attempts, "
              "tokens, worked, started, ended) VALUES (?,?,?,?,?,?,'running','','',0,0,0,?,0)",
              (tid, run["run_id"], P.id, key, side, n, c.clock()))
    st["try"] = {"id": tid, "run_id": run["run_id"], "pid": P.id, "task": key, "side": side, "n": n, "phase": "copy",
                 "at": os.path.join(_dir(c), _name(tid)), "sid": "", "attempt": 0, "worked": 0.0, "since": 0.0, "tokens": 0,
                 "over": False, "asks": 0, "quiet": 0.0, "compact": 0.0, "nudged": False, "last": ""}
    _step(c, P, run, st["try"])


def _task(c, pid: str, key: str) -> dict:
    r = c.store.q("SELECT data, text FROM fixed_tasks WHERE project_id=? AND task_key=?", (pid, key))
    return {**json.loads(r[0]["data"]), "text": r[0]["text"]}


def _settings(P) -> dict:
    """{file: text} for the copy: where the coding server finds the router, from the game's own file, and
    nothing else of it (no instructions, no tool servers, no agents)."""
    from foundry_automation import jsonc
    out = {}
    for name in ("kilo.jsonc", "kilo.json", "opencode.jsonc", "opencode.json"):
        try:
            with open(os.path.join(P.profile.workspace, name), encoding="utf-8-sig") as f:
                d = jsonc.parse(f.read())
        except (OSError, ValueError):
            continue
        out[name] = json.dumps({**{k: d[k] for k in ("$schema", "provider", "enabled_providers", "disabled_providers",
                                                     "model", "small_model") if k in d},
                                "snapshot": False, "share": "disabled", "autoupdate": False}, indent=2) + "\n"
    return out


def rules(command: str) -> list:
    """A session's permissions: the last one that fits counts. Everything is refused, then reading,
    searching and changing in its folder are allowed, and the one command."""
    from foundry_automation.role_rules import CONFIG_FILES, config_denies
    allow = [{"permission": p, "pattern": "*", "action": "allow"} for p in (
        "read", "list", "glob", "grep", "edit", "write", "patch", "multiedit", "apply_patch", "todowrite", "todoread")]
    return [{"permission": "*", "pattern": "*", "action": "deny"}, *allow,
            {"permission": "bash", "pattern": "*", "action": "deny"},
            {"permission": "bash", "pattern": command, "action": "allow"},
            *config_denies(), *({"permission": "read", "pattern": f, "action": "deny"} for f in CONFIG_FILES),
            {"permission": "external_directory", "pattern": "*", "action": "deny"}]


def _step(c, P, run: dict, cur: dict) -> None:
    calls, game = MC.of(c), _game(P)
    try:
        if cur["phase"] == "copy":
            x = _task(c, P.id, cur["task"])
            calls.get(("fixed", "copy", cur["id"]), lambda: game.copy(x, cur["at"], _settings(P)), WAIT_S)
            calls.done(("fixed", "copy", cur["id"]))
            if c.__dict__["_fixed"]["try"] is cur:
                _begin(c, P, run, cur, x, game)
        elif cur["phase"] == "work":
            if needed(c, run["backend"], begun=True):
                return _interrupt(c, "a sprint needed the local model")
            _watch(c, P, run, cur)
        elif cur["phase"] == "agree":
            _agree(c, P, run, cur, game)
        elif cur["phase"] == "judge":
            _judged(c, P, run, cur, game)
    except MC.Pending:
        return
    except Exception as e:                                        # noqa: BLE001
        _broken(c, f"{cur['phase']}: {type(e).__name__}: {e}"[:200])


def _begin(c, P, run: dict, cur: dict, x: dict, game) -> None:
    text = x["text"]
    if run["kind"] == "examples" and cur["side"] == "new":
        text += f"\n\n{json.loads(run['examples'])[cur['task']]}\n"
    from .adapters.laneclient import lane_host_meta
    task, agent = _name(cur["id"]), P.profile.client.get("agent") or "code"
    cur["sid"] = sid = P.client.start_session(
        directory=cur["at"], title=f"{task}: fixed test task", persona=run["persona"], agent=agent, permissions=rules(game.rule()),
        metadata={"project": P.id, "task": task, "run": cur["id"], "phase": "fixed_task", "attempt": 1,
                  "role": "implementer", "fixed_task": True, **lane_host_meta(P)})
    c.store.x("UPDATE fixed_tries SET session_id=? WHERE try_id=?", (sid, cur["id"]))
    from .adapters.clientset import worker_client_of
    # private at the router (client_auth.private): no learned rule, no past work, no training record. Pinned:
    # no other model of the persona's list may take over
    P.foundry.bind(sid, P.id, task, cur["id"], "implementer", run["persona"], purpose="implementer",
                   meta={"pinned_route": {"backend": run["backend"], "model": run["model"]}},
                   worker_client=worker_client_of(P.client, sid, c.helpers.settings(P)["worker_client"]))
    if run["kind"] == "checks" and cur["side"] == "new":
        cur["first"] = True                                       # a turn before the first attempt, in the same time
        return _ask(c, P, run, cur, text + CHECKS_TURN, more=False)
    _ask(c, P, run, cur, text)


# the help "checks first", as far as one session in a small copy can have it: nobody else reads the checks,
# and both sides know the task's own tests. What it shows is what writing more checks first adds to that.
CHECKS_TURN = """
## First only this
Before you build: write checks of your own for this step, as new files `tests/lune/specs/<name>.spec.luau` in the
form of the ones there. Test what the step must do and the cases a quick solution would miss, not what the tests
named above test already. Change nothing else and build nothing yet. Then stop.
"""


def _agree(c, P, run: dict, cur: dict, game) -> None:
    """Its checks are written: they are recorded, and it builds. Building before that costs an attempt."""
    key = ("fixed", "agree", cur["id"])
    own, built = MC.of(c).get(key, lambda: game.own_checks(cur["at"]), WAIT_S)
    MC.of(c).done(key)
    if _st(c)["try"] is not cur:
        return
    cur.update(first=False, own=own, attempt=cur["attempt"] + bool(built and run["attempts"] > 1))
    _ask(c, P, run, cur, ("Your checks are recorded: " + ", ".join(sorted(own)) + ". From now on do not change them.\n\n"
                          "Now build the step as described above, until they and the tests named there pass."
                          if own else "You wrote no checks. Now build the step as described above.")
         + " Change only code under `src`, and run the tests before you stop.")


def _ask(c, P, run: dict, cur: dict, text: str, more: bool = True) -> None:
    P.client.prompt(cur["sid"], text, directory=cur["at"], persona=run["persona"],
                    agent=P.profile.client.get("agent") or "code")
    cur["attempt"] += more
    cur.update(phase="work", since=c.clock(), asked=time.time(), quiet=0.0, compact=0.0)
    c.store.x("UPDATE fixed_tries SET attempts=? WHERE try_id=?", (cur["attempt"], cur["id"]))


def _watch(c, P, run: dict, cur: dict) -> None:
    now = c.clock()
    try:
        s = P.client.state(cur["sid"], directory=cur["at"], since_ts=cur["asked"])
        silent = s.status == "busy" and (s.unanswered or s.stalled or s.retry)
    except Exception as e:                                        # noqa: BLE001
        s, silent = None, type(e).__name__
    if s is not None and s.denial:
        return _broken(c, "the router refused the call", USAGE_S, counts=False)
    if silent:
        cur["quiet"] = cur["quiet"] or now
        if now - cur["quiet"] > QUIET_S:
            return _broken(c, "the coding server or the router did not answer for 5 minutes")
        return
    cur["quiet"] = 0.0
    if s.tokens:
        cur["tokens"] = sum(int(s.tokens.get(k) or 0) for k in ("input", "output", "reasoning", "cache_read"))
    if cur["worked"] + now - cur["since"] > run["minutes"] * 60 and s.status != "idle":
        cur["over"] = True
        P.client.abort(cur["sid"], directory=cur["at"])
        return _to_judge(c, P, run, cur)
    if s.status == "busy":
        cur["compact"] = (cur["compact"] or now) if s.compaction else 0.0
        if cur["compact"] and now - cur["compact"] > COMPACT_S:
            if cur["nudged"]:                                     # its room is used up: what is there counts
                cur["over"] = True
                return _to_judge(c, P, run, cur)
            cur["nudged"] = True
            cur["worked"] += now - cur["since"]
            _ask(c, P, run, cur, "Go on with the task.", more=False)
        return
    if s.status == "attention":
        q, cur["asks"] = s.question or {}, cur["asks"] + 1
        if cur["asks"] > ASKS:
            return _to_judge(c, P, run, cur)
        kind = q.get("kind") or "question"
        P.client.answer(cur["sid"], q.get("request_id") or "", ["reject", "not allowed here"] if kind == "permission" else
                        [["Decide it yourself; nobody answers questions here."]] * max(1, len(q.get("options") or [])),
                        directory=cur["at"], kind=kind)
        return
    if s.status == "error" and not FULL.search(s.error or ""):
        return _broken(c, "the session ended with an error")
    if s.status == "missing":
        return _broken(c, "the coding server lost the session")
    cur["over"] = cur["over"] or s.status == "error"
    _to_judge(c, P, run, cur)


def _to_judge(c, P, run: dict, cur: dict) -> None:
    cur["worked"] += c.clock() - cur["since"]
    cur["phase"] = "agree" if cur.get("first") and not cur["over"] else "judge"
    c.store.x("UPDATE fixed_tries SET worked=?, tokens=? WHERE try_id=?", (cur["worked"], cur["tokens"], cur["id"]))
    if cur["phase"] == "judge" and (cur["over"] or cur["attempt"] >= run["attempts"]):     # it asks the model nothing more
        c.store.release(P.id, HOLDER)
    _step(c, P, run, cur)


def _judged(c, P, run: dict, cur: dict, game) -> None:
    key, x = ("fixed", "judge", f"{cur['id']}-{cur['attempt']}"), _task(c, P.id, cur["task"])
    at, sid, prefix = cur["at"], cur["sid"], game.rule().rstrip("*")

    def work():
        seen = P.client.transcript(sid, directory=at)
        out = {"served": P.foundry.served_models(sid), "outside": outside(seen, game.changed(at), at, prefix),
               **game.judge(x, at, at + "-judge")}
        # its own checks (the help "checks first") run only when nothing it did or wrote leaves its folder
        return {**out, "own": game.own_failing(at, cur["own"]) if cur.get("own") and not out["outside"] else []}
    got = MC.of(c).get(key, work, WAIT_S)
    MC.of(c).done(key)
    if _st(c)["try"] is not cur:
        return
    served = got["served"] or {}
    other = [r for r in served.get("routes") or [] if (r.get("backend"), r.get("model")) != (run["backend"], run["model"])]
    if other:
        _finish(c, cur, "void", "another model answered")
        return _end(c, run, "stopped", f"another model answered: {other[0].get('backend')}/{other[0].get('model')}")
    if not served.get("routes"):
        return _broken(c, "the router does not say which model answered")
    if got["outside"]:
        _finish(c, cur, "void", got["outside"])
        last = c.store.q("SELECT state, task_key FROM fixed_tries WHERE run_id=? AND state IN ('solved','failed','void') "
                         "ORDER BY rowid DESC LIMIT ?", (run["run_id"], VOID_ROW))
        if len(last) == VOID_ROW and all(r["state"] == "void" for r in last) and len({r["task_key"] for r in last}) > 1:
            # the model's way of working, not the tasks: what was set aside for it comes back
            for k in {r["task_key"] for r in last}:
                c.store.x("UPDATE fixed_tasks SET state='on', why='' WHERE project_id=? AND task_key=? AND state='out' "
                          "AND why LIKE ?", (P.id, k, f"%{_REACHED}"))
            return _end(c, run, "stopped", f"{VOID_ROW} tries in a row reached outside their folder; the last: {got['outside']}")
        n = c.store.q("SELECT COUNT(*) AS n FROM fixed_tries WHERE run_id=? AND task_key=? AND state='void'",
                      (run["run_id"], cur["task"]))[0]["n"]
        if n >= VOIDS:
            c.store.x("UPDATE fixed_tasks SET state='out', why=? WHERE project_id=? AND task_key=?",
                      (f"{n} {_REACHED}", P.id, cur["task"]))
            _drop(c, run, cur["task"])
        return
    last = cur["over"] or cur["attempt"] >= run["attempts"]
    if got["solved"] and (last or not got["own"]):                # the task's own tests decide, for both sides
        return _finish(c, cur, "solved")
    if last:
        return _finish(c, cur, "failed", "its time or room was used up" if cur["over"] else "")
    _ask(c, P, run, cur, "The check is not passed yet:\n" + "\n".join(f"- {x[:400]}" for x in [*got["failing"], *got["own"]])
         + "\n\nGo on. Change only code under `src`, and run the tests before you stop.")


def _finish(c, cur: dict, state: str, why: str = "") -> None:
    st, P = _st(c), c.projects.get(cur["pid"])
    st["try"] = None
    c.store.x("UPDATE fixed_tries SET state=?, why=?, worked=?, tokens=?, ended=? WHERE try_id=?",
              (state, why[:300], cur["worked"], cur["tokens"], c.clock(), cur["id"]))
    c.store.release(cur["pid"], HOLDER)
    st["trash"] += [(cur["pid"], cur["at"]), (cur["pid"], cur["at"] + "-judge")]
    if state != "interrupted":
        st.update(bad=0, again=0.0)
    if P is not None and cur["sid"]:
        _hush(P, cur["sid"], cur["at"])


def _interrupt(c, why: str) -> None:
    """The try under way ends without an answer, whatever it has done so far, and is made again."""
    st = _st(c)
    if st["try"]:
        _finish(c, st["try"], "interrupted", why)
        st["again"] = c.clock() + LOOK_S


def _broken(c, why: str, wait: float = BAD_S, counts: bool = True) -> None:
    st = _st(c)
    _interrupt(c, why)
    st["bad"] += counts
    st["last"] = why
    st["again"] = c.clock() + wait


# ---- did it stay in its folder --------------------------------------------------------------------

_REACHED = "tries of it reached outside their folder"
# (the last: a name after the backslashes and a part below it, for "\\d+" is a pattern and no path)
_ELSEWHERE = re.compile(r"""@lune/(?:net|process)|["'`](?:[A-Za-z]:[\\/]|/(?:home|Users|mnt|etc|root|var|opt)/|~/|"""
                        r"""\\{2,4}[A-Za-z0-9][\w.$-]+[\\/])""")
# What may stand around the one command: a step into a folder (the coding server does not ask about it, so
# `_plain` looks where it goes), and its errors thrown away
_STEP = re.compile(r"""(?:cd|chdir|pushd|sl|set-location)\s+(?:/d\s+|-(?:literal)?path\s+)?"""
                   r"""("[^"$`\n]+"|'[^'\n]+'|[^\s;&|<>"'`$()]+)\s*(?:&&|;)\s*""", re.I)
_QUIET = re.compile(r"\s2>\s*(?:\$null|/dev/null)(?=\s|$)", re.I)


def _within(root: str, path: str) -> bool:
    full = os.path.normcase(os.path.realpath(path))
    return full == root or full.startswith(root + os.sep)


def _plain(cmd: str, root: str, at: str) -> str:
    """The command without harmless steps into the try's own folder before it and without `2>$null`."""
    while m := _STEP.match(cmd):
        to = m[1].strip("\"'")
        if foundry_platform.is_windows():                                       # (Git Bash: /c/x is C:/x)
            to = re.sub(r"^/([A-Za-z])(?=/|$)", r"\1:/", to)
        at = os.path.join(at, to)
        if to[:1] in ("~", "-") or not _within(root, at):         # (home, or where it was before)
            break
        cmd = cmd[m.end():]
    return _QUIET.sub("", cmd)


def outside(messages: list, changed: list, at: str, prefix: str) -> str:
    """What a session did outside its folder, "" when nothing: a command that is not the one allowed, a tool
    nobody gave it, a path elsewhere, or code of its own that reads other places. A refused call is none."""
    root = os.path.normcase(os.path.realpath(at))
    for m in messages or []:
        for p in (m.get("parts") or []) if isinstance(m, dict) else []:
            s = p.get("state") if isinstance(p, dict) and isinstance(p.get("state"), dict) else {}
            if not isinstance(p, dict) or p.get("type") != "tool" or s.get("status") != "completed":
                continue
            tool, given = str(p.get("tool") or ""), s.get("input") if isinstance(s.get("input"), dict) else {}
            if tool not in TOOLS:
                return f"it used the tool {tool[:60]}"
            if tool == "bash":
                cmd = _plain(str(given.get("command") or "").strip(), root, os.path.join(at, str(given.get("workdir") or "")))
                if not cmd.startswith(prefix) or re.search(r"[;|`$\n]|&&|>(?!&)", cmd):
                    return "it ran another command"
            if tool == "glob" and re.search(r"\.\.|^[\\/]|^\w:", str(given.get("pattern") or "")):
                return "glob reached another folder"
            for k in ("filePath", "file_path", "path", "workdir", "cwd", "directory"):
                v = given.get(k)
                if isinstance(v, str) and v and not _within(root, os.path.join(at, v)):
                    return f"{tool} reached another folder"
    for path, text in changed:
        if text is None:
            return "a file it wrote is too large to be looked at"
        if _ELSEWHERE.search(text) or ("@lune/fs" in text and ".." in text):
            return "a file it wrote reads other places"
    return ""


# ------------------------------------------------------------------------- the figures

def _apart(a: int, b: int) -> bool:
    """Two counts of rare things differ by more than chance."""
    return abs(a - b) > 2 * math.sqrt(a + b) if a + b else False


SAYS = {"gain": "clear gain", "none": "no clear gain", "loss": "clear loss", "few": "too few tasks"}


def _repeats(store, run: dict) -> list:
    """The other finished comparisons of the same help with the same persona, model and limits that share a
    task with this one: asked often enough, chance alone says "gain" once."""
    rows = store.q("SELECT * FROM fixed_runs WHERE project_id=? AND kind=? AND state='done' AND persona=? AND backend=? AND "
                   "model=? AND minutes=? AND attempts=? AND run_id != ? ORDER BY started",
                   tuple(run[k] for k in ("project_id", "kind", "persona", "backend", "model", "minutes", "attempts", "run_id")))
    mine = set((run["asked"] or {}).items())
    return [r for r in map(_run, rows) if mine & set((r["asked"] or {}).items())]


def result(store, run: dict, alone: bool = False) -> dict:
    """{of, now, new, diff, margin, says, text, tasks: [...], attempts, minutes, tokens, interrupted, void}.
    A share is the mean over the tasks that both sides finished; a difference counts above twice its
    standard error, and never below one task. `alone`: without a word about other comparisons like it."""
    rows = store.q("SELECT * FROM fixed_tries WHERE run_id=?", (run["run_id"],))
    mine = set(run["tasks"])
    done = [r for r in rows if r["state"] in ("solved", "failed") and r["task_key"] in mine]
    by: dict = {}
    for r in done:
        by.setdefault(r["task_key"], {s: [] for s in SIDES})[r["side"]].append(r["state"] == "solved")
    both = [k for k in run["tasks"] if k in by and all(by[k][s] for s in SIDES)]
    each = [{"key": k, **{s: sum(by[k][s]) for s in SIDES}, **{f"{s}_of": len(by[k][s]) for s in SIDES}} for k in both]
    out = {"of": len(both), "tasks": each,
           **{k: {s: sum(r["state"] == k and r["side"] == s for r in rows) for s in SIDES} for k in ("interrupted", "void")}}
    for name, get in (("attempts", lambda r: r["attempts"]), ("minutes", lambda r: r["worked"] / 60),
                      ("tokens", lambda r: r["tokens"])):
        out[name] = {s: round(sum(get(r) for r in done if r["side"] == s) / max(1, sum(r["side"] == s for r in done)), 1)
                     for s in SIDES}
    if both:
        d = [t["new"] / t["new_of"] - t["now"] / t["now_of"] for t in each]
        mean = sum(d) / len(d)
        spread = sum((x - mean) ** 2 for x in d) / max(1, len(d) - 1)
        margin = max(2 * math.sqrt(spread / len(d)), 1 / len(d))
        out.update({s: round(100 * sum(t[s] / t[f"{s}_of"] for t in each) / len(each), 1) for s in SIDES},
                   diff=round(100 * mean, 1), margin=round(100 * margin, 1))
        beyond = abs(mean) > margin + 1e-9
    if len(both) < MIN_TASKS:
        out["says"] = "few"
        out["text"] = f"Too few tasks: {len(both)} were finished by both sides, {MIN_TASKS} are needed."
    elif run["kind"] == "itself":
        out["says"] = "differs" if beyond else "same"
        out["text"] = ("The two sides were equal, and still they differ by more than chance. No comparison counts on this "
                       "ground. By luck alone that happens in about 6 of 100 cases; you may run it once more." if beyond else
                       # (as below: what would be seen in 4 of 5 cases)
                       f"The two equal sides came out equal, as they should. This check could only show a difference of "
                       f"about {round(142 * margin)} points or more; a smaller one could well have been missed.")
    else:
        out["says"] = ("gain" if mean > 0 else "loss") if beyond else "none"
        out["text"] = {"gain": "Clear gain: with the help it solves more, by more than chance.",
                       "loss": "Clear loss: with the help it solves less, by more than chance.",
                       # seen in 4 of 5 cases: 2.84 standard errors, where the line is at 2
                       "none": f"No clear gain. That is no proof that the help does nothing: a gain under about "
                               f"{round(142 * margin) if both else 0} points could well have been missed."}[out["says"]]
        others = [] if alone else _repeats(store, run)
        if others:
            said = ", ".join(SAYS[result(store, r, alone=True)["says"]] for r in others)
            out["text"] += f" This is one of {len(others) + 1} comparisons with the same conditions; the others said: {said}. " \
                           "Each one can say gain or loss by luck alone: count them together."
    for k, word in (("void", "void"), ("interrupted", "interrupted")):
        a, b = out[k]["now"], out[k]["new"]
        if _apart(a, b):
            out["text"] += f" Careful: the two sides differ clearly in {word} tries ({a} and {b}), so they did not run alike."
    return out


def status(c, P) -> dict:
    """The page's part (admins only: control_center._fixed_view). `apart`: for the training data. While it
    is off and always was, one look whether there is a table is all, once per start."""
    out = {"on": on(P), "able": callable(getattr(P.adapter, "fixed_tasks", None))}
    st = _st(c)
    if out["on"]:
        st["any"] = True
    elif "any" not in st:
        st["any"] = _has(c.store.q)
    if st["any"]:
        out["apart"] = sorted(sprints(c.store.q, P.id))
    if not out["on"] or not out["able"]:
        return out
    migrate(c.store)
    st, lim = _st(c), limits(P)
    persona = P.profile.persona("implementer")
    room = TEXTS
    tasks = []
    rows = _rows(c.store, P.id)
    for r in rows:
        room -= len(r["text"])
        tasks.append({"key": r["task_key"], "sprint": r["sprint"], "kind": r["kind"], "title": r["title"], "state": r["state"],
                      "lines": r["data"].get("lines"), "tests": len(r["data"].get("decide") or []),
                      "text": r["text"] if room > 0 else ""})
    names = {r["task_key"]: (r["sprint"], r["title"]) for r in c.store.q(
        "SELECT task_key, sprint, title FROM fixed_tasks WHERE project_id=?", (P.id,))}
    aside = c.store.q("SELECT why, COUNT(*) AS n FROM fixed_tasks WHERE project_id=? AND state='out' GROUP BY why "
                      "ORDER BY n DESC LIMIT 8", (P.id,))
    runs = []
    for r in map(_run, c.store.q("SELECT * FROM fixed_runs WHERE project_id=? ORDER BY started DESC LIMIT ?", (P.id, SHOWN))):
        x = {**{k: r[k] for k in ("run_id", "kind", "persona", "backend", "model", "times", "minutes", "attempts", "state",
                                  "note", "by_who", "started", "ended")}, "tasks": len(r["tasks"])}
        if r["state"] == "done":
            got = result(c.store, r)
            x["result"] = {**got, "tasks": [{**t, "sprint": names.get(t["key"], ("", ""))[0],
                                             "title": names.get(t["key"], ("", ""))[1]} for t in got["tasks"]]}
        elif r["state"] in LIVE:
            x["live"] = _progress(c, r, names)
        runs.append(x)
    look = st["looking"].get(P.id)
    out.update(tasks=tasks, runs=runs, limits=lim, persona=persona, note=st["last"],
               aside=[{"why": r["why"], "n": r["n"]} for r in aside],
               collecting=bool(c.store.meta(f"fixed_looking:{P.id}")),
               left=len((look or {}).get("todo") and look["todo"][1] or []), waits=(look or {}).get("note") or "",
               compare=_why_not(c.store, P), cost=_cost(c.store, P))
    return out


def _cost(store, P) -> dict:
    """{real, each: minutes of a try, times: [{times, hours}]}: how long a comparison with each of TIMES takes
    with the tasks of now. `real`: from finished tries under these limits; before there are PACE of them, the
    most it can be by the limit of a try."""
    lim = limits(P)
    rows = store.q("SELECT t.started, t.ended FROM fixed_tries t JOIN fixed_runs r ON r.run_id=t.run_id WHERE t.project_id=? "
                   "AND t.state IN ('solved','failed') AND r.minutes=? AND r.attempts=? ORDER BY t.ended DESC LIMIT 200",
                   (P.id, lim["minutes"], lim["attempts"]))
    real = len(rows) >= PACE
    each = sum(r["ended"] - r["started"] for r in rows) / len(rows) / 60 if real else lim["minutes"]
    n = len(_rows(store, P.id, "on")) or lim["count"]
    return {"real": real, "each": round(each, 1), "tasks": n,
            "times": [{"times": t, "hours": round(n * t * 2 * each / 60, 1)} for t in TIMES]}


def _why_not(store, P) -> str:
    """Why no help can be compared yet, as far as it can be told without asking the router: by
    the conditions of the newest finished comparison of the model with itself."""
    r = store.q("SELECT persona, backend, model FROM fixed_runs WHERE project_id=? AND kind='itself' AND state='done' ORDER "
                "BY started DESC LIMIT 1", (P.id,))
    return may_compare(store, P, r[0]["persona"], r[0])[0] if r else "first compare the model with itself"


def _progress(c, run: dict, names: dict) -> dict:
    """A comparison under way: everything but how the sides do."""
    st = _st(c)
    rows = c.store.q("SELECT state, side, started, ended FROM fixed_tries WHERE run_id=?", (run["run_id"],))
    done = [r for r in rows if r["state"] in ("solved", "failed")]
    of = len(run["tasks"]) * run["times"] * 2
    cur = st["try"] if st["try"] and st["try"]["run_id"] == run["run_id"] else None
    out = {"done": len(done), "of": of, "wait": "" if cur else st["wait"],
           "task": " ".join(names.get(cur["task"], ("", ""))).strip() if cur else "", "attempt": cur["attempt"] if cur else 0,
           **{k: {s: sum(r["state"] == k and r["side"] == s for r in rows) for s in SIDES} for k in ("interrupted", "void")}}
    if len(done) >= PACE:
        each = sum(r["ended"] - r["started"] for r in done) / len(done) / 60
        out.update(pace=round(each, 1), hours=round(each * (of - len(done)) / 60, 1))
    return out


__all__ = ["APART", "HOLDER", "KINDS", "Kept", "SETTING", "WHILE_PAUSED", "collect", "limits", "migrate", "needed", "on",
           "order", "outside", "pause", "rest", "result", "running", "set_task", "sprints", "start", "status", "stop", "text_of", "tick",
           "wanted"]
