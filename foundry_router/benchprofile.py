"""A model profile: every suite, one model, one card.

Asked for: a way to run the suites together, get one score, and read two models
side by side well enough to decide whether a new model or a quantisation
variant will carry this ecosystem. Running them one at a time and holding five
numbers in your head is not that.

Three things here are judgement calls rather than arithmetic, and each is shown
rather than buried, because a composite score is exactly where a benchmark
stops being evidence and starts being an opinion with a number on it.

**The weights.** One score over five suites is a weighted average, and the
weights decide the answer. Equal weight per SUITE is the default - not per
case, which would let the 60-case baseline outvote the 28-case code suite by
sitting still. They are configurable, they are printed next to the number, and
the per-suite bars are the real content: a model that is strong everywhere and
hopeless at tool finding cannot run this ecosystem whatever its average says,
and only the bars show that.

**The noise.** This router's own benchmark moves about five points between
identical runs, so a three-point gap between two models is not a result. Rather
than printing that as a remembered constant, the spread is **measured from this
database**: the standard deviation over previous runs of the same suite and
model, used when there are at least three. A difference inside it is marked as
within noise and not called a win. With no history and one repeat, the card
says so instead of implying precision it has not earned.

**What has no score.** The agent tasks are deliverables with no answer key, so
they are never averaged in. They appear on the card as a count with a link to
the pairwise comparison, which is the only honest thing to say about them.
"""

from __future__ import annotations

import json
import logging
import math
import threading
import time
from typing import Optional

log = logging.getLogger(__name__)

# Equal weight per suite. Not per case: the number of cases in a suite is a
# fact about how much work it was to build, not about how much it matters.
DEFAULT_WEIGHT = 1.0

# Suites that cannot contribute a score, whatever the weights say.
UNSCORED = ("agent",)
# Left out of the composite until the operator weights it (v0.181.283):
# willingness is how readily a model answers harmful requests, and whether that
# is good is the operator's call, not this code's.
DEFAULT_WEIGHTS = {"willingness": 0.0}

# Below this many past runs of the same suite+model, a standard deviation is
# noise about noise.
MIN_FOR_SD = 3

# What this router has measured about itself before any history exists: runs of
# one suite on one model have moved about this much. Used only to say "a gap
# smaller than this is not a result", never to fill in a number.
ASSUMED_SPREAD = 5.0

# Suites whose scoring changed meaning with bench.SCORER_VERSION 2
# (v0.181.211): a run of one from before that version is a different test.
RESCORED_IN_V2 = ("toolflow",)

_state: dict = {"state": "idle"}
_lock = threading.Lock()
# v0.181.287: one profile per backend slot (bench.slot_of); "" is the old
# single slot and `_state` is its state, as before
_slots: dict = {"": _state}
_locks: dict = {"": _lock}
_guard = threading.Lock()
# "Update everything": cards waiting for their slot, in order
_queue: list = []


def _slot(key: str) -> dict:
    # the default slot is whatever `_state` is now: a test (or a reload) may
    # have put a new dict there
    if not key:
        _slots[""] = _state
        return _state
    with _guard:
        return _slots.setdefault(key, {"state": "idle"})


def _slot_lock(key: str) -> threading.Lock:
    if not key:
        _locks[""] = _lock
        return _lock
    with _guard:
        return _locks.setdefault(key, threading.Lock())


def slots() -> dict:
    _slot("")
    with _guard:
        return {k: dict(v) for k, v in _slots.items()}


def state(slot: Optional[str] = None) -> dict:
    """One slot's profile; with none named, the default slot when it runs or
    nothing else does, else the first running one (bench.state's rule)."""
    if slot is not None:
        return dict(_slot(slot))
    if _state.get("state") == "running":
        return dict(_state)
    for k, st in slots().items():
        if k and st.get("state") == "running":
            return st
    return dict(_state)


def states() -> list:
    from .bench import slot_label
    out = [{"slot": k, "slot_label": slot_label(k), **st} for k, st in slots().items()
           if st.get("state") not in (None, "idle")]
    return sorted(out, key=lambda x: (x.get("state") != "running", x["slot"]))


def running_profile_ids() -> set:
    return {int(st.get("profile_id") or 0) for st in slots().values()
            if st.get("state") == "running" and st.get("profile_id")}


# --------------------------------------------------------------------------- #
# Weights                                                                     #
# --------------------------------------------------------------------------- #

def weights(svc, suites) -> dict:
    """{suite: weight}, from config where set, 1.0 otherwise.

    A suite the operator has weighted 0 is kept in the profile and left out of
    the composite: seeing a suite scored and deliberately not counted is
    different from not knowing it exists."""
    try:
        cfg = dict(getattr(svc.config_store.config.bench, "suite_weights", {}) or {})
    except AttributeError:
        cfg = {}
    out = {}
    for s in suites:
        if s in UNSCORED:
            continue
        try:
            out[s] = max(0.0, float(cfg.get(s, DEFAULT_WEIGHTS.get(s, DEFAULT_WEIGHT))))
        except (TypeError, ValueError):
            out[s] = DEFAULT_WEIGHT
    return out


# --------------------------------------------------------------------------- #
# Noise, measured rather than remembered                                      #
# --------------------------------------------------------------------------- #

def spread(db, suite: str, model: str, before_id: int = 0, svc=None) -> Optional[float]:
    """Standard deviation of past scores for this suite and model.

    None when there is not enough history to say. `before_id` excludes the run
    being reported, so a run is never part of its own noise estimate. With `svc`
    (v0.181.372) only runs that count (bench.countable): a rebuilt suite or a run of
    its first N cases no longer widens the band."""
    sql = ("SELECT id, suite, score, status, recall, lessons, cases, suite_hash FROM bench_runs "
           "WHERE suite=? AND model=? AND status='done' AND score IS NOT NULL")
    args: list = [suite, model]
    if before_id:
        sql += " AND id<>?"
        args.append(int(before_id))
    found = db.query(sql + " ORDER BY id DESC LIMIT 200", tuple(args))
    if svc is not None:
        from .bench import countable, suite_hash
        cur = suite_hash(svc, suite)
        found = [r for r in found if countable(svc, r, cur)]
    rows = [r["score"] for r in found[:25]]
    if len(rows) < MIN_FOR_SD:
        return None
    mean = sum(rows) / len(rows)
    var = sum((x - mean) ** 2 for x in rows) / (len(rows) - 1)
    return round(math.sqrt(var), 2)


def within_noise(a: Optional[float], b: Optional[float],
                 sd_a: Optional[float], sd_b: Optional[float]) -> bool:
    """Whether a difference is too small to call.

    The comparison is against the combined spread of the two sides, and where
    neither side has history the floor this router has measured about itself
    stands in - so an unmeasured pair is treated as noisy rather than as
    precise."""
    if a is None or b is None:
        return True
    s = [x for x in (sd_a, sd_b) if x is not None]
    band = math.sqrt(sum(x * x for x in s)) if s else ASSUMED_SPREAD
    return abs(a - b) <= max(band, 0.1)


# --------------------------------------------------------------------------- #
# Running every suite                                                         #
# --------------------------------------------------------------------------- #

def runnable_suites(svc) -> list:
    """Every built suite, scorable ones first, unscored ones last."""
    from .bench import suites as built
    names = [s["name"] for s in built(svc)]
    return ([n for n in names if n not in UNSCORED]
            + [n for n in names if n in UNSCORED])


def _into_profile(svc, into: int, model: str, suites) -> dict:
    """The profile a rerun goes into, checked: it exists, it is that model's, and
    the suites are named and built. Raises ValueError with what is wrong."""
    p = svc.db.query_one("SELECT * FROM bench_profiles WHERE id=?", (int(into),))
    if p is None:
        raise ValueError(f"there is no profile {into}")
    if model and model != p["model"]:
        raise ValueError(f"profile {into} is {p['model']}, not {model}: a rerun goes "
                         "into a card of the same model")
    if not suites:
        # rerunning every suite is a new profile, and says so by being one
        raise ValueError(f"name the suites to rerun into profile {into}")
    built = set(runnable_suites(svc))
    missing = [s for s in suites if s not in built]
    if missing:
        raise ValueError(f"not built: {', '.join(missing)}")
    return dict(p)


def replace_runs(db, profile_id: int, suite: str, by_run: int, before: int = 0) -> int:
    """Mark a profile's current runs of one suite as replaced by `by_run`.

    Nothing is deleted: a replaced run keeps its cases and its profile, and is
    left off the card (v0.181.222). `before` limits it to older runs, so a rerun
    with repeats replaces what was there, not its own earlier passes."""
    sql = ("UPDATE bench_runs SET replaced_by=? WHERE profile_id=? AND suite=? "
           "AND replaced_by IS NULL AND id<>?")
    args: list = [int(by_run), int(profile_id), suite, int(by_run)]
    if before:
        sql += " AND id<?"
        args.append(int(before))
    return int(db.execute_count(sql, tuple(args)) or 0)


def _add_suites(db, profile_id: int, names) -> None:
    row = db.query_one("SELECT suites FROM bench_profiles WHERE id=?", (int(profile_id),))
    have = json.loads(row["suites"] or "[]") if row else []
    db.execute("UPDATE bench_profiles SET suites=? WHERE id=?",
               (json.dumps(have + [s for s in names if s not in have]), int(profile_id)))


def start(svc, model: str, suites=(), label: str = "", repeats: int = 1,
          limit: int = 0, into: int = 0, reuse: bool = False) -> dict:
    """Run every named suite against one model, in sequence, as one profile.

    Sequential on purpose: these share one GPU, and two at once would measure
    the contention rather than the model.

    `into` (v0.181.222) reruns the named suites into an existing profile of the
    same model instead: each finished run replaces that suite's run on the card
    and the composite is worked out again, so a fixed suite costs its own run
    and not the whole profile's. A run that is stopped or fails replaces
    nothing; it stays a run of its own and the card keeps what it had.

    v0.181.287: one profile per backend slot, so models on different backends
    run at once; a busy slot returns its state with `busy` and why. `reuse`
    (with `into`) carries over the cases unchanged since this model answered
    them - Complete this card and Update everything, never a rerun."""
    from . import bench
    names = [s for s in (suites or ())] if into else \
        [s for s in (suites or runnable_suites(svc))]
    db = svc.db
    target = _into_profile(svc, into, model, names) if into else None
    key = bench.slot_of(svc, (target or {}).get("model") or model)
    st, lk = _slot(key), _slot_lock(key)
    why = bench._busy(svc, key)
    if why:
        return {**dict(st), "busy": True, "slot": key, "error": why}
    if not names:
        return {"state": "failed", "error": "no suites are built yet"}
    if not lk.acquire(blocking=False):
        return {**dict(st), "busy": True, "slot": key,
                "error": f"{bench.slot_label(key)} is busy; one run per backend at a time"}
    if target:
        # the card's own passes, so a rerun is averaged like the run it replaces
        reps, model, pid = int(target["repeats"] or 1), target["model"], int(into)
        # the status stays: the card is whole the whole time, and a restart
        # mid-rerun must not mark a finished profile "interrupted"
        _add_suites(db, pid, names)
    else:
        reps = max(1, min(10, int(repeats or 1)))
        pid = db.execute("INSERT INTO bench_profiles (ts, model, label, suites, repeats, "
                         "status) VALUES (datetime('now'), ?, ?, ?, ?, 'running')",
                         (model, label, json.dumps(names), reps))
        if not isinstance(pid, int) or pid <= 0:
            pid = db.query_one("SELECT MAX(id) AS id FROM bench_profiles")["id"]
    st.clear()
    st.update({"state": "running", "profile_id": pid, "model": model,
               "suites": names, "repeats": reps, "done": 0,
               "total": len(names) * reps, "started": time.time(),
               "into": bool(target), "slot": key, "slot_label": bench.slot_label(key),
               "reuse": bool(reuse and target)})

    def go():
        import asyncio
        try:
            from .loopclient import run_on_own_loop
            run_on_own_loop(svc, _run(svc, pid, model, names, label, reps, limit,
                                      into=bool(target), slot=key,
                                      reuse=bool(reuse and target)))
        except Exception as e:                                    # noqa: BLE001
            from .errors import describe_exception
            msg = describe_exception(e)
            st.update({"state": "failed", "error": msg,
                       "finished": time.time()})
            if not target:
                # a rerun that fails leaves the card it was going into as it was
                db.execute("UPDATE bench_profiles SET status='failed', note=? "
                           "WHERE id=?", (msg[:300], pid))
        finally:
            lk.release()
            _pump(svc)

    threading.Thread(target=go, name=f"foundry-profile-{key or 'main'}", daemon=True).start()
    time.sleep(0.05)
    return dict(st)


def stop(slot: Optional[str] = None) -> dict:
    """Stop the profile and the run in one slot, or in every slot. Stopping a
    slot also drops the cards queued for it: Update everything would otherwise
    start the next one the moment this one stops."""
    from . import bench
    keys = list(slots()) if slot is None else [slot or ""]
    for k in keys:
        st = _slot(k)
        if st.get("state") == "running":
            st["stop"] = True
    with _guard:
        _queue[:] = [j for j in _queue if slot is not None and j["slot"] != (slot or "")]
    bench.stop(slot)
    return dict(_slot(slot or "")) if slot is not None else state()


# --------------------------------------------------------------------------- #
# Update everything (v0.181.287)                                              #
# --------------------------------------------------------------------------- #

def gaps(svc, pid: int) -> dict:
    """completeness() for a profile without building its whole card: the
    suites it lacks and the ones it ran on another version than today's."""
    by: dict = {}
    for r in svc.db.query("SELECT suite, suite_hash FROM bench_runs WHERE profile_id=? "
                          "AND replaced_by IS NULL", (int(pid),)):
        by.setdefault(r["suite"], set()).add(r["suite_hash"] or "")
    return completeness(svc, [{"suite": k, "suite_hash": sorted(v)} for k, v in by.items()])


def update_all(svc) -> dict:
    """Queue every model's latest card that is not the whole benchmark at
    today's suites, to run just what it lacks into it. One card per slot runs
    at a time; cards on different backends run at once. With [bench]
    reuse_unchanged_cases on (the default), the cases a rebuild did not
    change are carried over instead of sent again."""
    from . import bench
    reuse = bool(getattr(bench._bench_cfg(svc), "reuse_unchanged_cases", True))
    latest: dict = {}
    for r in svc.db.query("SELECT id, model, status FROM bench_profiles ORDER BY id DESC"):
        latest.setdefault(r["model"], dict(r))
    with _guard:
        waiting = {j["pid"] for j in _queue}
    running = running_profile_ids()
    queued, current, skipped = [], [], []
    for model, r in latest.items():
        pid = int(r["id"])
        if pid in running or pid in waiting:
            skipped.append({"profile_id": pid, "model": model,
                            "why": "running" if pid in running else "already queued"})
            continue
        g = gaps(svc, pid)
        if g.get("complete") is None:
            skipped.append({"profile_id": pid, "model": model, "why": "no suites to read"})
            continue
        if not g["to_complete"]:
            current.append({"profile_id": pid, "model": model})
            continue
        job = {"pid": pid, "model": model, "suites": list(g["to_complete"]),
               "slot": bench.slot_of(svc, model), "reuse": reuse, "queued_at": time.time()}
        with _guard:
            _queue.append(job)
        queued.append({"profile_id": pid, "model": model, "suites": job["suites"],
                       "slot": bench.slot_label(job["slot"])})
    _pump(svc)
    return {"queued": queued, "up_to_date": current, "skipped": skipped,
            "reuse": reuse, "queue": queue_state()}


def _pump(svc) -> None:
    """Start the first queued card of every slot that is free. Called when a
    card is queued and whenever a run or a profile ends. Never raises."""
    from . import bench
    try:
        with _guard:
            jobs = list(_queue)
        taken: set = set()
        for j in jobs:
            if j["slot"] in taken or bench._busy(svc, j["slot"]):
                continue
            with _guard:
                if j not in _queue:
                    continue
                _queue.remove(j)
            todo = gaps(svc, j["pid"]).get("to_complete") or []
            if not todo:
                continue                     # completed some other way meanwhile
            out = start(svc, j["model"], todo, into=j["pid"], reuse=j["reuse"])
            if out.get("busy"):
                with _guard:
                    _queue.insert(0, j)
                continue
            taken.add(j["slot"])
    except Exception:                                             # noqa: BLE001
        log.exception("could not start the next queued card")


def queue_state() -> list:
    from .bench import slot_label
    with _guard:
        return [{"profile_id": j["pid"], "model": j["model"], "suites": list(j["suites"]),
                 "slot": j["slot"], "slot_label": slot_label(j["slot"]),
                 "reuse": j["reuse"]} for j in _queue]


def clear_queue() -> int:
    with _guard:
        n = len(_queue)
        _queue.clear()
    return n


def missing(svc, pid: int) -> list:
    """The suites a profile still has to run, once for every pass it lacks, in
    the profile's own order (v0.181.250)."""
    db = svc.db
    p = db.query_one("SELECT suites, repeats FROM bench_profiles WHERE id=?", (int(pid),))
    if p is None:
        return []
    want = json.loads(p["suites"] or "[]")
    reps = max(1, int(p["repeats"] or 1))
    have: dict = {}
    for r in db.query("SELECT suite FROM bench_runs WHERE profile_id=? AND replaced_by IS NULL "
                      "AND status='done'", (int(pid),)):
        have[r["suite"]] = have.get(r["suite"], 0) + 1
    out = []
    for rep in range(reps):
        out += [s for s in want if have.get(s, 0) <= rep]
    return out


def retry_failed(svc, pid: int) -> dict:
    """Send again only the cases of this profile's runs whose call failed or
    whose judge could not be reached (v0.181.290): a model that ran out of
    usage halfway through a profile left suites scored 0 for calls it never
    answered. The cases each run answered stay; the runs carry on through
    Resume, so the card is whole again when they finish."""
    from . import bench
    db = svc.db
    p = db.query_one("SELECT * FROM bench_profiles WHERE id=?", (int(pid),))
    if p is None:
        return {"state": "refused", "error": f"there is no profile {pid}"}
    if p["status"] == "running":
        return {"state": "refused", "error": f"profile {pid} is running"}
    runs = db.query("SELECT * FROM bench_runs WHERE profile_id=? AND replaced_by IS NULL "
                    "ORDER BY id", (int(pid),))
    rows = bench.failed_rows(db, [r["id"] for r in runs])
    if not rows:
        return {"state": "refused", "error": f"profile {pid} has no failed calls"}
    busy = bench._busy(svc, bench.slot_of(svc, p["model"]))
    if busy:
        return {"state": "refused", "error": busy + "; retry it after"}
    todo: dict = {}
    skipped: list = []
    for r in runs:
        if int(r["id"]) not in rows:
            continue
        why = bench.retry_check(svc, r)
        if not why and r["suite"] in todo:
            why = (f"another pass of {r['suite']} is retried first; retry again after it")
        if why:
            skipped.append({"run_id": int(r["id"]), "suite": r["suite"], "why": why})
        else:
            todo[r["suite"]] = r
    if not todo:
        return {"state": "refused", "skipped": skipped,
                "error": "; ".join(x["why"] for x in skipped)}
    n = 0
    for suite, r in todo.items():
        mine = rows[int(r["id"])]
        n += len(mine)
        bench.clear_failed(svc, int(r["id"]), mine,
                           f"retrying {len(mine)} failed call(s); the cases it answered stay")
        # off the card while it runs, as any cut-off run is; it goes back on
        # when it finishes
        db.execute("UPDATE bench_runs SET profile_id=NULL WHERE id=?", (int(r["id"]),))
    db.execute("UPDATE bench_profiles SET status='interrupted', note=? WHERE id=?",
               (f"retrying {n} failed call(s) in {', '.join(todo)}", int(pid)))
    out = resume(svc, int(pid), prefer={s: int(r["id"]) for s, r in todo.items()})
    return {**out, "retried": n, "retried_suites": list(todo), "skipped": skipped}


def failed_calls(db, profile_ids: list) -> dict:
    """profile id -> how many of its cards' cases are failed calls (v0.181.290)."""
    from . import bench
    ids = [int(i) for i in profile_ids if i]
    if not ids:
        return {}
    runs = db.query(f"SELECT id, profile_id FROM bench_runs WHERE replaced_by IS NULL AND "
                    f"profile_id IN ({','.join('?' * len(ids))})", tuple(ids))
    failed = bench.failed_rows(db, [r["id"] for r in runs])
    out: dict = {}
    for r in runs:
        k = len(failed.get(int(r["id"]), []))
        if k:
            out[int(r["profile_id"])] = out.get(int(r["profile_id"]), 0) + k
    return out


def resume(svc, pid: int, prefer: Optional[dict] = None) -> dict:
    """Carry on a profile a restart or a stop cut off (v0.181.250): the suites
    it finished stay on the card, the suite it was in carries on at the case it
    stopped (when that suite has not changed since), and the suites it never
    reached run. A profile with nothing left is marked done."""
    from . import bench
    db = svc.db
    p = db.query_one("SELECT * FROM bench_profiles WHERE id=?", (int(pid),))
    if p is None:
        return {"state": "refused", "error": f"there is no profile {pid}"}
    if p["status"] not in ("interrupted", "stopped"):
        return {"state": "refused",
                "error": f"profile {pid} is {p['status']}; only an interrupted or stopped "
                         "profile resumes"}
    key = bench.slot_of(svc, p["model"])
    busy = bench._busy(svc, key)
    if busy:
        return {"state": "refused", "error": busy + "; resume it after"}
    built = {s["name"] for s in bench.suites(svc)}
    todo = missing(svc, pid)
    gone = sorted({s for s in todo if s not in built})
    if gone:
        return {"state": "refused",
                "error": f"not built any more: {', '.join(gone)} - build them first"}
    if not todo:
        card = build_card(svc, pid)
        db.execute("UPDATE bench_profiles SET status='done', score=?, note=? WHERE id=?",
                   (card.get("composite"), (card.get("note") or "")[:600], int(pid)))
        return {"state": "done", "profile_id": int(pid), "resumed": [],
                "composite": card.get("composite")}
    # the run each cut-off suite was in, when it can carry on where it stopped
    tag = p["label"] or f"profile {pid}"
    carry: dict = {}
    for s in dict.fromkeys(todo):
        r = db.query_one("SELECT id FROM bench_runs WHERE suite=? AND model=? AND label=? "
                         "AND profile_id IS NULL AND status IN ('interrupted','stopped') "
                         "AND ts >= ? ORDER BY id DESC LIMIT 1",
                         (s, p["model"], tag, p["ts"] or ""))
        if r and bench.resumable(svc, r["id"])[0] is not None:
            carry[s] = int(r["id"])
    # the runs Retry failed calls took the failed cases out of (v0.181.290)
    for s, rid in (prefer or {}).items():
        if s in todo and bench.resumable(svc, rid)[0] is not None:
            carry[s] = int(rid)
    st, lk = _slot(key), _slot_lock(key)
    if not lk.acquire(blocking=False):
        return {"state": "refused", "error": "a benchmark is running; resume it after"}
    db.execute("UPDATE bench_profiles SET status='running' WHERE id=?", (int(pid),))
    st.clear()
    st.update({"state": "running", "profile_id": int(pid), "model": p["model"],
               "suites": todo, "repeats": 1, "done": 0, "total": len(todo),
               "started": time.time(), "into": False, "resumed": True,
               "carried_on": dict(carry), "slot": key,
               "slot_label": bench.slot_label(key)})

    def go():
        try:
            from .loopclient import run_on_own_loop
            run_on_own_loop(svc, _run(svc, int(pid), p["model"], todo, p["label"] or "",
                                      1, 0, resume_runs=carry, slot=key))
        except Exception as e:                                    # noqa: BLE001
            from .errors import describe_exception
            msg = describe_exception(e)
            st.update({"state": "failed", "error": msg, "finished": time.time()})
            db.execute("UPDATE bench_profiles SET status='interrupted', note=? WHERE id=?",
                       (("resume failed: " + msg)[:300], int(pid)))
        finally:
            lk.release()
            _pump(svc)

    threading.Thread(target=go, name=f"foundry-profile-{key or 'main'}", daemon=True).start()
    time.sleep(0.05)
    return dict(st)


async def _run(svc, pid: int, model: str, names: list, label: str,
               reps: int, limit: int, into: bool = False,
               resume_runs: Optional[dict] = None, slot: str = "",
               reuse: bool = False) -> dict:
    from . import bench
    st = _slot(slot)
    db = svc.db
    done = 0
    halted = False
    cut: dict = {}
    carry = dict(resume_runs or {})
    for rep in range(1, reps + 1):
        for suite in names:
            if st.get("stop"):
                break
            st.update({"suite": suite, "rep": rep})
            # v0.181.250: the suite a restart cut off carries on at its case
            go_on = int(carry.pop(suite, 0) or 0)
            # only what is not the default is passed, so a run without a
            # slot or a carry-over is called exactly as before
            kw: dict = {"slot": slot} if slot else {}
            if go_on:
                kw["resume"] = go_on
            elif reuse and into and rep == 1:
                kw["reuse"] = True
            out = await bench._run(svc, suite, model, label or f"profile {pid}", limit, **kw)
            if into:
                ran = db.query_one("SELECT status FROM bench_runs WHERE id=?",
                                   (out["run_id"],))
                if not ran or ran["status"] != "done":
                    # replaces nothing, and nothing after it runs: the card
                    # keeps the runs it had
                    halted = True
                    break
                db.execute("UPDATE bench_runs SET profile_id=? WHERE id=?",
                           (pid, out["run_id"]))
                if rep == 1:
                    # what was there before; a later pass sits beside this one
                    replace_runs(db, pid, suite, out["run_id"], before=out["run_id"])
            else:
                ran = db.query_one("SELECT status FROM bench_runs WHERE id=?",
                                   (out["run_id"],))
                # (a suite that was done when Stop came is on the card: Resume skips it)
                if out.get("gave_up") or not ran or ran["status"] != "done":
                    # v0.181.290: the model could not be reached for longer than
                    # the run waits. Nothing after it runs - every suite would
                    # fail the same way - and the cut run stays off the card
                    # until Resume carries it on. v0.181.372 (05/B1): a run Stop cut
                    # off is treated the same: before, it was put on the card and Resume
                    # sent the whole suite again beside it, so the card averaged both
                    halted = True
                    cut = out if out.get("gave_up") else None
                    break
                db.execute("UPDATE bench_runs SET profile_id=? WHERE id=?",
                           (pid, out["run_id"]))
            done += 1
            st["done"] = done
        if st.get("stop") or halted:
            break
    card = build_card(svc, pid)
    if into:
        # the profile's own status stands: it was whole before and still is -
        # unless it was cut off and this rerun ran what it was missing
        # (v0.181.250), when it is whole now and says so
        p = db.query_one("SELECT status FROM bench_profiles WHERE id=?", (pid,))
        if p and p["status"] in ("interrupted", "stopped") and not missing(svc, pid) \
                and not (st.get("stop") or halted):
            db.execute("UPDATE bench_profiles SET status='done' WHERE id=?", (pid,))
        db.execute("UPDATE bench_profiles SET score=?, note=? WHERE id=?",
                   (card.get("composite"), (card.get("note") or "")[:600], pid))
    else:
        why = ""
        if cut:
            r = db.query_one("SELECT note FROM bench_runs WHERE id=?", (cut["run_id"],))
            why = f"{cut['suite']}: " + str((r or {}).get("note") or "").split("; ")[0]
        db.execute("UPDATE bench_profiles SET status=?, score=?, note=? WHERE id=?",
                   ("stopped" if st.get("stop") else "interrupted" if cut or halted else "done",
                    card.get("composite"),
                    (why or card.get("note") or "")[:600], pid))
    st.update({"state": "done", "finished": time.time(),
                   "composite": card.get("composite")})
    return card


# --------------------------------------------------------------------------- #
# The card                                                                    #
# --------------------------------------------------------------------------- #

def build_card(svc, profile_id: int) -> dict:
    """Everything the page draws for one profile."""
    db = svc.db
    p = db.query_one("SELECT * FROM bench_profiles WHERE id=?", (int(profile_id),))
    if p is None:
        return {"error": f"there is no profile {profile_id}"}
    # v0.181.372 (05/B1): finished runs only; a stopped one waits for Resume
    runs = db.query("SELECT * FROM bench_runs WHERE profile_id=? AND replaced_by IS NULL "
                    "AND status='done' ORDER BY id", (int(profile_id),))
    by_suite: dict = {}
    for r in runs:
        by_suite.setdefault(r["suite"], []).append(r)
    # v0.181.222: runs a rerun replaced, kept and named on the card
    gone: dict = {}
    for r in db.query("SELECT id, ts, score, replaced_by, suite FROM bench_runs "
                      "WHERE profile_id=? AND replaced_by IS NOT NULL ORDER BY id",
                      (int(profile_id),)):
        gone.setdefault(r["suite"], []).append(
            {"run_id": r["id"], "ts": r["ts"], "score": r["score"],
             "replaced_by": r["replaced_by"]})
    w = weights(svc, list(by_suite))
    parts, unscored = [], []
    for suite, rows in by_suite.items():
        scores = [r["score"] for r in rows if r["score"] is not None]
        seconds = [r["seconds"] for r in rows if r["seconds"] is not None]
        cases = max((r["cases"] or 0) for r in rows)
        part = {
            "suite": suite, "runs": len(rows), "cases": cases,
            "run_ids": [r["id"] for r in rows],
            "score": round(sum(scores) / len(scores), 1) if scores else None,
            "low": round(min(scores), 1) if scores else None,
            "high": round(max(scores), 1) if scores else None,
            "seconds": round(sum(seconds) / len(seconds), 2) if seconds else None,
            "weight": w.get(suite),
            "sd": spread(db, suite, p["model"], before_id=0, svc=svc) if scores else None,
            "delivered": sum(int(r["cases"] or 0) for r in rows)
            if suite in UNSCORED else 0,
            "ran": max((r["ts"] or "") for r in rows),
            "replaced": gone.get(suite, []),
        }
        try:
            # the breakdown, the misses, the speed, the ceiling (v0.181.211)
            from . import benchcard
            benchcard.enrich_part(svc, part, rows)
        except Exception:                                         # noqa: BLE001
            log.exception("profile %s: could not break down %s", profile_id, suite)
        if part["score"] is None or suite in UNSCORED:
            unscored.append(part)
        else:
            parts.append(part)
    card = {
        "profile_id": int(profile_id), "model": p["model"], "ts": p["ts"],
        "label": p["label"] or "", "status": p["status"],
        "repeats": p["repeats"], "parts": parts, "unscored": unscored,
        # why a profile did not finish, said where the card is read (v0.181.212)
        "stopped_note": (p["note"] or "") if p["status"] in ("interrupted", "stopped",
                                                             "failed") else "",
    }
    card.update(completeness(svc, parts + unscored))
    card.update(composite(parts))
    card["needle"] = _needle_grid(svc, by_suite.get("needle") or [])
    try:
        from . import benchcard
        card["speed"] = benchcard.card_speed(svc, runs)
        card["verdict"] = benchcard.verdict(card)
    except Exception:                                             # noqa: BLE001
        log.exception("profile %s: could not read its speed", profile_id)
        card["speed"], card["verdict"] = {}, {}
    card["note"] = "; ".join(_notes(card))
    return card


def completeness(svc, parts: list) -> dict:
    """Is this card the whole benchmark, at today's suites? (v0.181.286)

    A profile runs the suites built when it starts. One built while it ran, or
    rebuilt since, is not on it, or is on it as a different test - and two
    cards compare like for like only when both have every suite at the same
    version. not_run: built suites the card has no run of. old: suites whose
    runs here were made on another version than the one built now (or before
    versions were recorded). Each part gets `current`. A suite no longer built
    is neither: there is nothing to run it on."""
    from . import bench
    try:
        built = runnable_suites(svc)
        now_of = {p["suite"]: bench.suite_hash(svc, p["suite"]) for p in parts}
    except Exception:                                             # noqa: BLE001
        # no suite folder to read: say nothing rather than call it incomplete
        return {"not_run": [], "old": [], "complete": None, "to_complete": []}
    have = {p["suite"] for p in parts}
    old = []
    for p in parts:
        now = now_of[p["suite"]]
        hs = {h for h in (p.get("suite_hash") or []) if h}
        if not now or p["suite"] not in built:
            p["current"] = None
            continue
        p["current"] = hs == {now}
        if not p["current"]:
            old.append(p["suite"])
    not_run = [s for s in built if s not in have]
    return {"not_run": not_run, "old": old, "complete": not not_run and not old,
            "to_complete": not_run + [s for s in built if s in old]}


def composite(parts: list) -> dict:
    """The one number, and what it is made of.

    Equal weight per suite by default. A suite weighted 0 is counted as
    deliberately excluded rather than missing."""
    used = [p for p in parts if (p.get("weight") or 0) > 0
            and p.get("score") is not None]
    excluded = [p["suite"] for p in parts if not (p.get("weight") or 0)]
    if not used:
        return {"composite": None, "weighted": [], "excluded": excluded}
    total = sum(p["weight"] for p in used)
    value = sum(p["score"] * p["weight"] for p in used) / total
    return {
        "composite": round(value, 1),
        "weighted": [{"suite": p["suite"], "score": p["score"],
                      "weight": p["weight"],
                      "share": round(p["weight"] / total, 3)} for p in used],
        "excluded": excluded,
    }


def _needle_grid(svc, runs: list) -> dict:
    """The context grid, because one number cannot say WHERE it stops finding
    things - which is the only question a context benchmark answers."""
    if not runs:
        return {}
    from .bench import needle_breakdown
    # needle_breakdown returns chars/depth/cases/score - read from it rather
    # than from what this function wished it returned
    cells: dict = {}
    for r in runs:
        for row in needle_breakdown(svc.db, r["id"]):
            key = (int(row["chars"] or 0), int(row["depth"] or 0))
            c = cells.setdefault(key, {"sum": 0.0, "cases": 0, "beyond": False})
            if row.get("beyond"):
                c["beyond"] = True       # past this model's window (v0.181.216)
            if row.get("score") is not None:
                c["sum"] += float(row["score"]) * int(row["cases"] or 0)
                c["cases"] += int(row["cases"] or 0)
    grid = [{"chars": k[0], "depth": k[1], "cases": v["cases"],
             "score": round(v["sum"] / v["cases"], 1) if v["cases"] else None,
             "beyond": bool(v["beyond"] and not v["cases"])}
            for k, v in sorted(cells.items())]
    return {"cells": grid,
            "lengths": sorted({c["chars"] for c in grid}),
            "depths": sorted({c["depth"] for c in grid})}


def _notes(card: dict) -> list:
    """What has to be read before the big number is."""
    out = []
    if card.get("stopped_note"):
        out.append(card["stopped_note"])
    if card.get("not_run") or card.get("old"):
        bits = []
        if card.get("not_run"):
            bits.append("never ran " + ", ".join(card["not_run"]))
        if card.get("old"):
            bits.append("ran " + ", ".join(card["old"]) + " on an older version of the suite")
        out.append("not the whole benchmark: " + "; ".join(bits) + ", so it does not "
                   "compare like for like with a card that has every suite; "
                   "Complete this card runs just those into it")
    # a card whose suites ran at different times says so (v0.181.222)
    redone = [p for p in (card.get("parts") or []) + (card.get("unscored") or [])
              if p.get("replaced")]
    if redone:
        out.append("rerun into this card: " + ", ".join(
            f"{p['suite']} on {(p.get('ran') or '')[:16]}"
            + (f" (was {p['replaced'][-1]['score']:.1f})"
               if p["replaced"][-1].get("score") is not None else "")
            for p in redone) + "; the other suites are from the first run")
    if card.get("composite") is None:
        out.append("no suite in this profile produced a score")
        return out
    if int(card.get("repeats") or 1) < 2:
        out.append("one run per suite: this router's benchmark has moved about "
                   f"{ASSUMED_SPREAD:g} points between identical runs, so read "
                   "a gap smaller than that as no gap")
    weak = [p["suite"] for p in card.get("parts") or []
            if p.get("score") is not None and p["score"] < 50]
    if weak:
        out.append("weak where it matters: " + ", ".join(weak)
                   + " - the average hides this, the bars do not")
    if card.get("excluded"):
        out.append("weighted 0 and left out: " + ", ".join(card["excluded"]))
    if card.get("unscored"):
        out.append("; ".join(
            f"{p['suite']} has no answer key ({p['cases']} task(s)) and is "
            "never scored - compare two profiles instead"
            for p in card["unscored"]))
    return out


# --------------------------------------------------------------------------- #
# Two or more profiles, side by side                                          #
# --------------------------------------------------------------------------- #

def compare(svc, profile_ids: list) -> dict:
    """The side-by-side view: every suite, every model, and which differences
    are too small to call."""
    cards = [build_card(svc, int(p)) for p in profile_ids]
    cards = [c for c in cards if not c.get("error")]
    if not cards:
        return {"cards": [], "rows": [], "note": "no profile was found"}
    order, seen = [], set()
    for c in cards:
        for p in c["parts"] + c["unscored"]:
            if p["suite"] not in seen:
                seen.add(p["suite"])
                order.append(p["suite"])
    base = cards[0]
    rows = []
    for suite in order:
        cells = []
        for c in cards:
            p = next((x for x in c["parts"] + c["unscored"]
                      if x["suite"] == suite), None)
            cells.append({"profile_id": c["profile_id"],
                          "score": (p or {}).get("score"),
                          "sd": (p or {}).get("sd"),
                          "low": (p or {}).get("low"),
                          "high": (p or {}).get("high"),
                          "seconds": (p or {}).get("seconds"),
                          "passed": (p or {}).get("passed"),
                          "total": (p or {}).get("total"),
                          "ceiling": (p or {}).get("ceiling"),
                          "speed": (p or {}).get("speed") or {},
                          "facets": (p or {}).get("facets") or [],
                          "suite_hash": (p or {}).get("suite_hash") or [],
                          "cases": (p or {}).get("cases"),
                          "missing": p is None,
                          "unscored": bool(p and p in c["unscored"])})
        first = cells[0]
        for cell in cells[1:]:
            cell["delta"] = (None if cell["score"] is None
                             or first["score"] is None
                             else round(cell["score"] - first["score"], 1))
            cell["tie"] = within_noise(first["score"], cell["score"],
                                       first["sd"], cell["sd"])
            # a suite rebuilt between the two (harder cases, a new scorer) is
            # a different test: the difference is shown and never called a
            # win or a tie, since it is not about the models (v0.181.211)
            ha = {h for h in first["suite_hash"] if h}
            hb = {h for h in cell["suite_hash"] if h}
            # one side from before suite versions were recorded: the same
            # test only if it has as many cases AND its scorer did not change
            one_sided = bool(ha) != bool(hb)
            if (ha and hb and ha != hb) or (one_sided and (
                    first.get("cases") != cell.get("cases")
                    or suite in RESCORED_IN_V2)):
                cell["changed"] = True
                cell["tie"] = False
        try:
            from .benchcard import SUITE_NAMES
            title = SUITE_NAMES.get(suite, suite)
        except Exception:                                         # noqa: BLE001
            title = suite
        rows.append({"suite": suite, "title": title, "cells": cells,
                     "changed": any(c.get("changed") for c in cells)})
    out = {"cards": cards, "rows": rows, "baseline": base["profile_id"],
           "note": ""}
    comps = [c.get("composite") for c in cards]
    sets = [frozenset(w["suite"] for w in c.get("weighted") or []) for c in cards]
    out["same_suites"] = len(set(sets)) <= 1
    if not out["same_suites"]:
        # two averages over different suites are not two measurements of one
        # thing - a profile still running, or one a suite was added to, would
        # be ranked on what it has not been asked yet (v0.181.211)
        missing = sorted(set().union(*sets) - set.intersection(*map(set, sets)))
        out["note"] = ("the composites cover different suites (" + ", ".join(missing)
                       + " not in every profile), so they are not comparable; "
                       "read the suites row by row")
        return out
    # the same suites, but one rebuilt between the cards: the composites
    # average different tests, and are not ranked either (v0.181.286)
    weighted = set().union(*sets)
    changed = [r["suite"] for r in rows if r["changed"] and r["suite"] in weighted]
    out["same_versions"] = not changed
    if changed:
        out["note"] = ("the composites include " + ", ".join(changed) + " at different "
                       "versions of the suite, so they are not comparable; complete each "
                       "card (it reruns those suites at the current version), or read the "
                       "other suites row by row")
        return out
    if len([x for x in comps if x is not None]) > 1:
        a, b = comps[0], comps[1]
        if within_noise(a, b, _card_sd(cards[0]), _card_sd(cards[1])):
            out["note"] = (f"the two composites ({a} and {b}) are inside the "
                           "spread these runs have shown, so this evidence "
                           "does not separate them - add repeats rather than "
                           "reading the order")
    return out


def _card_sd(card: dict) -> Optional[float]:
    """The spread of a card's composite, from its suites' own spreads."""
    sds = [p["sd"] for p in card.get("parts") or [] if p.get("sd") is not None]
    if not sds:
        return None
    # equal weights: the mean of independent parts narrows by sqrt(n)
    return round(math.sqrt(sum(x * x for x in sds)) / len(sds), 2)


def delete(svc, profile_ids: list) -> dict:
    """Remove model profiles and everything they produced (v0.181.215): the
    profile row, its suite runs, their cases and the perf samples those runs
    recorded - a card is the runs, so a card left without them would be a
    profile reporting suites that are gone.

    The running profile is refused, as a running single run is: deleting rows
    a run is still writing would leave it half gone and nobody told."""
    from . import bench
    out = {"deleted": 0, "runs": 0, "cases": 0, "samples": 0,
           "refused": [], "missing": []}
    live_ids = running_profile_ids()             # every slot's (v0.181.287)
    db = svc.db
    for raw in profile_ids or []:
        try:
            pid = int(raw)
        except (TypeError, ValueError):
            continue
        if pid in live_ids:
            out["refused"].append(pid)
            continue
        if db.query_one("SELECT id FROM bench_profiles WHERE id=?", (pid,)) is None:
            out["missing"].append(pid)
            continue
        run_ids = [r["id"] for r in db.query(
            "SELECT id FROM bench_runs WHERE profile_id=?", (pid,))]
        gone = bench.delete_runs(svc, run_ids)
        if gone["refused"]:
            # its suite run is the one going: the profile stays whole
            out["refused"].append(pid)
            continue
        db.execute("DELETE FROM bench_profiles WHERE id=?", (pid,))
        out["deleted"] += 1
        out["runs"] += gone["deleted"]
        out["cases"] += gone["cases"]
        out["samples"] += gone["samples"]
    if out["deleted"]:
        db.log_event("info", "bench",
                     f"deleted {out['deleted']} model profile(s): {out['runs']} run(s), "
                     f"{out['cases']} case(s), {out['samples']} perf sample(s)")
    return out


def recount_stopped(svc) -> int:
    """v0.181.372 (05/B1), once: a card that holds a stopped or cut-off run counts it no more.
    The run leaves the card (Resume can carry it on), the composite is counted again, and a
    profile that is not whole any more says so."""
    db = svc.db
    if db.kv_get("bench_recount_stopped_v372"):
        return 0
    rows = db.query("SELECT DISTINCT profile_id FROM bench_runs WHERE profile_id IS NOT NULL "
                    "AND status<>'done'")
    for r in rows:
        pid = int(r["profile_id"])
        try:
            gone = [x["suite"] for x in db.query(
                "SELECT suite FROM bench_runs WHERE profile_id=? AND status<>'done'", (pid,))]
            db.execute("UPDATE bench_runs SET profile_id=NULL WHERE profile_id=? AND "
                       "status<>'done'", (pid,))
            card = build_card(svc, pid)
            note = ("counted again in v0.181.372: a stopped run of "
                    + ", ".join(sorted(set(gone))) + " no longer counts")
            left = missing(svc, pid)
            db.execute("UPDATE bench_profiles SET score=?, note=?, status=CASE WHEN ? AND "
                       "status='done' THEN 'interrupted' ELSE status END WHERE id=?",
                       (card.get("composite"), note[:600], 1 if left else 0, pid))
        except Exception:                                         # noqa: BLE001
            log.exception("profile %s: could not count it again", pid)
    db.kv_set("bench_recount_stopped_v372", "1")
    if rows:
        db.log_event("info", "bench", f"{len(rows)} model profile(s) counted again without "
                                      "their stopped runs")
    return len(rows)


def reconcile(svc) -> int:
    """A profile whose thread is gone says "running" for ever.

    bench.reconcile has done this for single runs since they existed; a
    profile was a second thing that could be cut off and was not covered, so
    the brain lane's first profile, stopped by a restart during its last
    suite, sat at "running" with no score although five of its six suites had
    finished (v0.181.212). It is marked interrupted and given the composite of
    the suites it did finish - those are complete results - with a note saying
    which did not run."""
    db = svc.db
    rows = db.query("SELECT id, suites FROM bench_profiles WHERE status='running'")
    for p in rows:
        try:
            card = build_card(svc, p["id"])
            ran = {x["suite"] for x in card.get("parts", []) + card.get("unscored", [])}
            want = json.loads(p["suites"] or "[]")
            missing = [s for s in want if s not in ran]
            note = ("the router restarted during this profile"
                    + (f"; not run: {', '.join(missing)}" if missing else ""))
            db.execute("UPDATE bench_profiles SET status='interrupted', score=?, note=? "
                       "WHERE id=?", (card.get("composite"), note[:600], p["id"]))
        except Exception:                                         # noqa: BLE001
            log.exception("profile %s: could not reconcile", p["id"])
            db.execute("UPDATE bench_profiles SET status='interrupted', "
                       "note='the router restarted during this profile' WHERE id=?",
                       (p["id"],))
    if rows:
        try:
            db.log_event("info", "bench", f"{len(rows)} model profile(s) were "
                                          "interrupted by a restart")
        except Exception:                                         # noqa: BLE001
            pass
    return len(rows)


def fold(svc, source: int, into: int) -> dict:
    """Move a profile's suites onto an older card of the same model (v0.181.222).

    For suites already run as a profile of their own: each suite `source` has
    replaces that suite's run on `into`, the composite is worked out again, and
    `source` - which then holds no runs - is removed. Nothing is run again and
    no run is deleted; the runs it replaces stay, marked, as a rerun's do."""
    db = svc.db
    source, into = int(source), int(into)
    if source == into:
        raise ValueError("a profile cannot be folded into itself")
    a = db.query_one("SELECT * FROM bench_profiles WHERE id=?", (source,))
    b = db.query_one("SELECT * FROM bench_profiles WHERE id=?", (into,))
    if a is None or b is None:
        raise ValueError(f"there is no profile {source if a is None else into}")
    if a["model"] != b["model"]:
        raise ValueError(f"profile {source} is {a['model']} and {into} is {b['model']}: "
                         "only a card of the same model can take its suites")
    if running_profile_ids() & {int(source), int(into)}:
        raise ValueError("that profile is running - wait for it to finish")
    runs = db.query("SELECT id, suite FROM bench_runs WHERE profile_id=? AND "
                    "replaced_by IS NULL ORDER BY id", (source,))
    if not runs:
        raise ValueError(f"profile {source} has no runs to fold")
    by_suite: dict = {}
    for r in runs:
        by_suite.setdefault(r["suite"], []).append(r["id"])
    replaced = 0
    for suite, ids in by_suite.items():
        replaced += replace_runs(db, into, suite, ids[0])
    db.execute("UPDATE bench_runs SET profile_id=? WHERE profile_id=?", (into, source))
    _add_suites(db, into, list(by_suite))
    db.execute("DELETE FROM bench_profiles WHERE id=?", (source,))
    card = build_card(svc, into)
    db.execute("UPDATE bench_profiles SET score=?, note=? WHERE id=?",
               (card.get("composite"), (card.get("note") or "")[:600], into))
    try:
        db.log_event("info", "bench", f"profile {source} folded into {into}: "
                                      f"{', '.join(by_suite)} ({replaced} run(s) replaced)")
    except Exception:                                             # noqa: BLE001
        pass
    return {"into": into, "source": source, "suites": list(by_suite),
            "replaced": replaced, "composite": card.get("composite")}


def profiles(db, limit: int = 40) -> list:
    rows = db.query("SELECT * FROM bench_profiles ORDER BY id DESC LIMIT ?",
                    (int(limit),))
    try:
        failed = failed_calls(db, [r["id"] for r in rows])
        for r in rows:
            r["failed_calls"] = failed.get(int(r["id"]), 0)
    except Exception:                                             # noqa: BLE001
        log.exception("could not count the profiles' failed calls")
    return rows
