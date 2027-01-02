"""Limits that watch progress (v0.181.373).

`[automation] progress_limits` (off; on for a new Roblox game). Without it a sprint stops when it
has used its sessions, attempts, review calls or minutes, whether it moves or not: about 96% of
the sprints stopped that way were finished later. With it:

1. **A sprint goes on while it makes progress**: a new commit with work in it, a plan step, a gate
   row that was red and passes for the first time, a review finding that is closed. Its counters start
   again each time one runs out and there was progress since the last time.
2. **It stops when it does not**: the self-repair and the Lead get it first, as they get every stop,
   and what they do not settle is one question to the owner. At `progress_ceiling_sessions` building
   sessions (60; a continued session counts each time) the owner is asked at once. No timeout, no Lead
   and no policy answers it, and no chat: Inbox, or Unblock in the control center. "Go on" gives it a
   fresh budget (at the ceiling: that many sessions again), "stop" parks it.
3. **The same gate row red twice changes the approach**: the session gets what was tried since the
   row first failed and is told to prove the cause before it changes code again. (A review finding
   that comes back has had this from `recovery.assignment` all along.)

It needs `[lifecycle] obligations` (the budget ledger); without it the old counters stay.
"""

from __future__ import annotations

import json
import re

from . import states as S

SETTING = "progress_limits"
KIND = "sprint_limit"                    # the owner's question (obligations.OPERATOR_ONLY_KINDS)
CEILING, STUCK = "ceiling", "no_progress"
STOP = "stop the sprint (its work stays, the queue goes on)"
RENEWALS = 10 ** 6                       # per day: the progress and the ceiling are the limits
SHOWN = 6
TRIED = 8                                # commits named in the changed-approach text
GATE = "limit_gate"                      # event: which rows a gate run played red, and which it passed
HEADS = "limit_heads"                    # task data: [[time, commit]] a budget began at
NO = re.compile(r"^\s*(?:no|nope|don'?t|do\s+not|never|park|stop|abort|cancel|give\s+up|halt|end)\b", re.I)
YES = re.compile(r"^\s*(?:go\s+on|go\s+ahead|yes|yep|continue|keep\s+going|carry\s+on|ok(?:ay)?|sure)\b", re.I)


def on(c, P) -> bool:
    from .automation import get
    return get(P, SETTING) is True and bool(c._lc(P, "obligations"))


def ceiling(P) -> int:
    from .automation import get
    return max(0, int(get(P, "progress_ceiling_sessions") or 0))


# ---------------------------------------------------------------------------- progress

def _played(v) -> tuple:
    """({red}, {passed}) of the rows a gate run played itself. A run that timed out, what the host half
    checks and a result taken over from an earlier run say nothing about the sprint's work."""
    red: set = set()
    ok: set = set()
    if not isinstance(v, dict) or v.get("timeout"):
        return red, ok
    for k, r in (v.get("rows") if isinstance(v.get("rows"), dict) else {}).items():
        if isinstance(r, dict) and r.get("fresh"):
            (red if r.get("verdict") == "FAIL" else ok if r.get("verdict") == "PASS" else set()).add(str(k))
    if not isinstance(v.get("rows"), dict):
        for r in v.get("checks") or []:
            i = str(r.get("id") or "") if isinstance(r, dict) else ""
            if not i or i.startswith("host.") or "carried" in str(r.get("detail") or "")[:80].lower():
                continue
            got = str(r.get("result") or "").upper()
            if got == "FAIL" and r.get("required", True):
                red.add(i)
            elif got == "PASS":
                ok.add(i)
    return red, ok


def note_gate(c, P, tid: str, head: str, v) -> list:
    """Keep what a gate run says about the sprint's rows. Returns the rows that were red and pass for
    the first time."""
    if not on(c, P):
        return []
    red, ok = _played(v)
    runs = gates(c.store, P.id, tid)
    was = {x for r in runs for x in r["red"]}
    done = {x for r in runs for x in r["passed"]}
    if not red and not ok & was:
        return []
    d = {"head": str(head or ""), "red": sorted(red), "passed": sorted(ok & was)}
    while len(json.dumps(d)) > 3800:             # an event keeps 4,000 characters
        max(d["red"], d["passed"], key=len).pop()
    c.store.event(P.id, tid, GATE, detail=d)
    return [x for x in d["passed"] if x not in done]


def gates(store, pid: str, tid: str) -> list:
    """The sprint's gate runs, oldest first: [{ts, head, red: {row}, passed: {row}}]."""
    out = []
    for r in store.q("SELECT ts, detail FROM events WHERE project_id=? AND task_id=? AND kind=? ORDER BY id",
                     (pid, tid, GATE)):
        try:
            d = json.loads(r["detail"] or "{}")
        except ValueError:
            continue
        out.append({"ts": float(r["ts"] or 0), "head": str(d.get("head") or ""),
                    "red": set(d.get("red") or []), "passed": set(d.get("passed") or [])})
    return out


def _at(c, P, tid: str):
    """The checkout the sprint works in: its track's, when it runs on one."""
    return P if c.tracks.is_track(P) else c.tracks.project_for(P, {"task_id": tid})


def began(c, P, tid: str) -> None:
    """A budget begins here: what is committed from now on counts for the next one."""
    try:
        head = _at(c, P, tid).ws.head()
    except Exception:                                            # noqa: BLE001 (a slot that is away)
        return
    old = ((c.store.task(P.id, tid) or {}).get("data") or {}).get(HEADS) or []
    c.store.merge_data(P.id, tid, **{HEADS: (old + [[c.clock(), head]])[-20:]})


def _commits(c, P, tid: str, since: float):
    """How many commits with this sprint's work are on the branch since the budget of `since` began,
    read from git: a session that was cut off or went on after its first turn left them too. The plan,
    documents and pictures, and the coordinator's own commits are no work. None: git cannot say."""
    from .profile import matches_any
    from .quality import paper
    t = c.store.task(P.id, tid) or {}
    d = t.get("data") or {}
    base = next((h for ts, h in reversed(d.get(HEADS) or []) if float(ts) <= since + 5), "") \
        or d.get("task_base") or t.get("base_sha") or ""
    try:
        P = _at(c, P, tid)
        head = P.ws.head()
        if not base or not P.ws.is_ancestor(base, head):
            return None
        spec = P.adapter.describe(tid)
        log = P.ws.run("log", "--no-merges", "--first-parent", "--name-only", "--format=%x01%s", f"{base}..{head}",
                       "--") if base != head else ""
    except Exception:                                            # noqa: BLE001
        return None
    n = 0
    for part in log.split("\x01")[1:]:
        subject, *files = [x.strip() for x in part.split("\n") if x.strip()] or [""]
        n += "coordinator)" not in subject and any(not paper(f) and matches_any(f, spec.scope) for f in files)
    return n


def _closed(store, pid: str, tid: str, since: float) -> list:
    """Findings of a review round that the next round of the same role no longer asks for."""
    from . import quality as Q
    by: dict = {}
    for v in store.reviews(pid, tid):
        if v.get("valid"):
            by.setdefault(v.get("role") or "", []).append(v)
    out = []
    for revs in by.values():
        rs = [r for r in Q.rounds(revs) if r["whole"]]
        for a, b in zip(rs, rs[1:]):
            if a["sha"] == b["sha"] or max(float(v["ts"] or 0) for v in b["reviews"]) <= since:
                continue
            still = [x for v in b["reviews"] for x in Q.asked(v)]
            out += [f for v in a["reviews"] for f in Q.asked(v)
                    if not any(Q.same(f, x) for x in still)]
    return out


def said_go(c, pid: str, tid: str, since: float) -> list:
    """The owner's "go on" answers after `since`."""
    _ = c.obligations
    return [r for r in c.store.q(
        "SELECT answer, answered_ts FROM decisions WHERE project_id=? AND task_id=? AND kind=? AND status IN "
        "('answered', 'superseded') AND answered_ts>? ORDER BY answered_ts", (pid, tid, KIND, float(since or 0)))
            if _goes_on(r["answer"])]


def gains(c, P, tid: str, since: float) -> list:
    """What moved after `since`, in plain words ([] = nothing). The owner's "go on" counts too:
    that answer is what the next budget stands on."""
    from . import budget_policy
    _ = c.recovery                               # its table is there
    pid, store, out = P.id, c.store, []
    out += ["you said to go on"] * len(said_go(c, pid, tid, since))
    new = _commits(c, P, tid, float(since or 0))
    if new:
        out.append(f"{new} new commit(s)")
    n = 0 if new is not None else store.q("SELECT COUNT(*) AS n FROM progress_marks WHERE project_id=? AND task_id=? AND ts>? "
                "AND head!='' AND head!=prev_head AND work_files>0", (pid, tid, float(since or 0)))[0]["n"]
    if n:
        out.append(f"{n} session(s) with new commits")
    out += [f"plan step: {x}" for x in budget_policy.steps_since(c, pid, tid, since)]
    done: set = set()
    for r in gates(store, pid, tid):             # a row counts once: one that flips is no progress
        if r["ts"] > since:
            out += [f"gate row {x} passes now" for x in sorted(r["passed"] - done)]
        done |= r["passed"]
    out += [f"closed finding: {f['text'][:90]}" for f in _closed(store, pid, tid, since)]
    return out


def _epoch(c, pid: str, tid: str) -> float:
    from .obligations import budget_epoch
    return float(budget_epoch(c.store.task(pid, tid)) or 0)


def sessions(c, pid: str, tid: str) -> int:
    """The sprint's building sessions since it began (or was opened again), a continued one each time.
    One that the coordinator itself saw die with the tools does not count (what a session writes in
    its report changes nothing here), and no more of those than the ceiling."""
    ids = [r["session_id"] for r in c.store.q(
        "SELECT session_id FROM sessions WHERE project_id=? AND task_id=? AND role='implementer' AND "
        "created_ts>=?", (pid, tid, _epoch(c, pid, tid)))]
    dead = 0
    for sid in ids:
        s = c.store.session(sid) or {}
        d = s.get("data") if isinstance(s.get("data"), dict) else {}
        dead += str(s.get("outcome") or "") in c.recovery.INFRA_OUTCOMES or bool(d.get("infra_stop"))
    more = c.store.q("SELECT COUNT(*) AS n FROM events WHERE project_id=? AND task_id=? AND "
                     "kind='fast_lane_continuation' AND ts>=?", (pid, tid, _epoch(c, pid, tid)))[0]["n"]
    P = c.projects.get(pid)
    return len(ids) - min(dead, ceiling(P) if P is not None else 0) + int(more)


# ---------------------------------------------------------------------------- the owner's question

def _asked(c, pid: str, tid: str) -> list:
    _ = c.obligations                            # its table is there
    out = []
    for r in c.store.q("SELECT decision_id, status, answer, evidence FROM decisions WHERE project_id=? "
                       "AND task_id=? AND kind=? AND opened_ts>=? ORDER BY opened_ts, decision_id",
                       (pid, tid, KIND, _epoch(c, pid, tid))):
        out.append({**r, "why": (json.loads(r["evidence"] or "{}") or {}).get("why")})
    return out


def read(option: str, text: str):
    """The owner's answer as it is kept: {"go_on": True, ...}, {"stop": True, ...}, or None when it
    says neither (then it is asked for again, never taken as a yes)."""
    option, text = str(option or "").strip(), str(text or "").strip()
    first = option or text
    if NO.match(first):
        if not option and re.search(r"\bgo\s+on\b|\bcontinue\b|\bkeep\s+going\b", text, re.I):
            return None                          # "do not touch the shop, go on"
        return {"stop": True, "option": option, "reason": text or option}
    if YES.match(first) and not (option and NO.match(text) and len(text.split()) < 4):
        return {"go_on": True, "option": option or "go on", "strategy": text}
    return None


def _goes_on(answer) -> bool:
    try:
        a = json.loads(answer) if isinstance(answer, str) else answer
    except ValueError:
        return False
    return isinstance(a, dict) and a.get("go_on") is True


def _granted(c, pid: str, tid: str) -> int:
    """How often the owner said "go on" at the ceiling: each time is that many sessions again."""
    return sum(1 for d in _asked(c, pid, tid) if d["why"] == CEILING
               and d["status"] in ("answered", "superseded") and _goes_on(d["answer"]))


def over_ceiling(c, P, t: dict) -> int:
    """The building sessions of a sprint that reached the ceiling (0 = it did not)."""
    top = ceiling(P)
    if not top or not on(c, P):
        return 0
    n = sessions(c, P.id, t["task_id"])
    return n if n >= top * (1 + _granted(c, P.id, t["task_id"])) else 0


def at_ceiling(c, P, t: dict) -> bool:
    """Before a new building session: True = the sprint reached the ceiling and waits."""
    n = over_ceiling(c, P, t)
    if not n:
        return False
    ask(c, P, t, CEILING, f"it has used {n} building sessions")
    return True


def ask(c, P, t: dict, why: str, text: str, resume: str = S.READY, reason: str = "",
        evidence: dict | None = None) -> str:
    """The sprint waits for the owner's answer. One question at a time; the same one is shown
    again when something else took the sprint out of the wait without an answer."""
    from . import budget_policy
    pid, tid = P.id, t["task_id"]
    old = _asked(c, pid, tid)
    t = c.store.task(pid, tid) or t
    did = next((d["decision_id"] for d in old if d["status"] == "open"), "")
    if not did:
        n, top = sessions(c, pid, tid), ceiling(P)
        since = 0.0 if why == CEILING else budget_policy.progress_floor(c, t)
        moved = gains(c, P, tid, since)
        last = [str(x)[:300] for x in ((t.get("data") or {}).get("findings") or [])[:4]]
        go = f"go on: up to {top} more sessions" if why == CEILING else "go on: try again with a fresh budget"
        q = (f"{tid} is not finished: {text}. "
             + (f"So far: {_short(moved)}. " if moved else "Nothing moved since its last budget. ")
             + (f"Open now: {'; '.join(last)[:600]}. " if last else "")
             + f"Should it go on? (question {len(old) + 1} about this sprint, {n} building sessions)")
        did = c.obligations.open_decision(pid, tid, KIND, q, evidence={
            "why": why, "sessions": n, "progress": moved[-SHOWN:], "reason": (reason or text)[:300],
            "findings": last}, options=[go, STOP], blocks=[tid])
        c.store.event(pid, tid, "sprint_limit", detail={"why": why, "sessions": n, "reason": (reason or text)[:300],
                                                        "progress": len(moved), "decision_id": did})
    cur = c.store.task(pid, tid) or t
    if cur["state"] != S.BLOCKED:
        c._lc_wait(P, t, [did], text, resume, evidence)
        return did
    # parked a moment ago: the owner's question takes the place of the stop
    data = {k: v for k, v in (cur.get("data") or {}).items() if k != "lc_stop"}
    c.store.update_task(pid, tid, blocker=f"waiting for the owner's answer {did}: {text}"[:1000], data={
        **data, "blocker_class": "decision", "decision_wait": {
            "ids": [did], "resume": resume, "since": c.clock(), "why": text[:500],
            "question_hashes": c._lc_question_hashes([did])}})
    return did


def _short(moved: list) -> str:
    more = len(moved) - SHOWN
    return "; ".join(moved[-SHOWN:]) + (f"; and {more} more" if more > 0 else "")


def parked(c, P, t: dict, decision: dict, why: str) -> None:
    """A stop no person chose (the self-repair gave up, or the Lead or a policy said stop): the owner
    is asked instead of a sprint that stands still in silence."""
    if not on(c, P) or (decision or {}).get("authority") in (None, "", "operator"):
        return
    did = decision["decision_id"]
    with c.store.tx():                           # a restart in the middle: resume_parked asks again
        ask(c, P, t, STUCK, "the automatic repairs did not get it further", reason=str(why))
        c.store.x("UPDATE decisions SET status='withdrawn' WHERE decision_id=? AND status='answered'", (did,))


def resume_parked(c, P, t: dict) -> None:
    """A sprint that stands parked by such a stop with nobody asked: the coordinator went down between
    the two, or the setting was switched on since."""
    stop = (t.get("data") or {}).get("lc_stop") or {}
    d = c.obligations.decision(stop["decision_id"]) if stop.get("decision_id") and on(c, P) else None
    if d and d.get("status") == "answered":
        parked(c, P, t, d, str(t.get("blocker") or ""))


def answered(c, P, d: dict) -> None:
    """The owner said "go on": their words go to the next session, and the self-repair and the
    no-progress question begin again. The fresh budget is a renewal (budget_policy.try_renew)."""
    from .decision_policy import LOG_KEY
    if not _goes_on(d.get("answer")):
        return
    pid, tid = P.id, d["task_id"]
    drop = (LOG_KEY, "no_progress_continued", "no_progress_self_repairs", "lc_stall_consult")
    data = (c.store.task(pid, tid) or {}).get("data") or {}
    if any(k in data for k in drop):
        c.store.update_task(pid, tid, data={k: v for k, v in data.items() if k not in drop})
    began(c, P, tid)
    fl = data.get("fast_lane")
    if isinstance(fl, dict) and fl.get("red_gates"):
        c.store.merge_data(pid, tid, fast_lane={**fl, "red_gates": 0})
    said = d["answer"].get("strategy")
    if said and str(said).strip() not in (d.get("options") or []):
        c.store.add_operator_message(f"internal:sprint-limit:{d['decision_id']}", pid, tid, "", "task",
                                     "next_session", d.get("actor") or "operator",
                                     f"The owner let this sprint go on and said: {str(said).strip()[:2000]}")


def owner_way(c, P, t: dict) -> str:
    """The owner's "go on" as the next session's strategy, once: the guards against a sprint that
    stands still do not ask again what the owner just answered ('' = none is waiting)."""
    if not on(c, P):
        return ""
    pid, tid = P.id, t["task_id"]
    _ = c.recovery
    last = c.store.q("SELECT MAX(ts) AS ts FROM progress_marks WHERE project_id=? AND task_id=?", (pid, tid))
    got = said_go(c, pid, tid, float(last[0]["ts"] or 0))
    if not got:
        return ""
    said = str(json.loads(got[-1]["answer"]).get("strategy") or "").strip()
    return "The owner was asked whether this sprint should go on and said yes." + (
        f" In the owner's words: {said[:2000]}" if said else
        " Take another way than the sessions before: read their findings first.")


def waits(c, pid: str, tid: str) -> str:
    """The question ('' = none) only the owner answers that this sprint stands on."""
    from . import checks_done
    said_wait = checks_done.waits(c, pid, tid)        # his "wait" about checks that cannot be run
    if said_wait:
        return said_wait
    P = c.projects.get(pid)
    if P is None or not on(c, P):
        return ""
    return next((d["decision_id"] for d in _asked(c, pid, tid) if d["status"] == "open"), "") or (
        own_stop(c, pid, tid) or {}).get("decision_id", "")


def own_stop(c, pid: str, tid: str):
    did = (((c.store.task(pid, tid) or {}).get("data") or {}).get("lc_stop") or {}).get("decision_id")
    d = c.obligations.decision(did) if did else None
    return d if d and d.get("kind") == KIND and d.get("authority") == "operator" else None


ONLY_YOU = ("it waits for the owner's own answer ({}): answer it in the Inbox, or press Unblock on the sprint "
            "in the control center")


def owner_only(c, pid: str, tid: str) -> None:
    """For everything but the owner's own hand (a chat, a plan of the assistant, the command line):
    raises when the sprint stands on that question."""
    did = waits(c, pid, tid)
    if did:
        raise ValueError(f"{tid}: " + ONLY_YOU.format(did))


def track_waits(c, pid: str, name: str) -> None:
    """The same for a whole track: to stop it cancels its sprints."""
    for tid in (c.store.track(pid, name) or {}).get("sprints") or []:
        owner_only(c, pid, tid)


def cancelled(c, pid: str, tid: str) -> None:
    """The sprint was cancelled, and its question with it: a later reopen starts without either."""
    P = c.projects.get(pid)
    if P is None or not on(c, P):
        return
    for d in _asked(c, pid, tid):
        if d["status"] == "open":
            c.store.x("UPDATE decisions SET status='withdrawn' WHERE decision_id=? AND status='open'",
                      (d["decision_id"],))
            c.store.event(pid, tid, "decision_withdrawn", detail={
                "decision_id": d["decision_id"], "by": "cancel", "reason": "the sprint was cancelled"})
    if own_stop(c, pid, tid):
        c.store.merge_data(pid, tid, lc_stop=None)


def owner_unblocked(c, pid: str, tid: str, actor: str, channel: str = "") -> None:
    """The owner pressed Unblock on a sprint that waits on this question, or that their own "stop"
    parked: that is its "go on" (what they wrote goes to the next session as with every unblock)."""
    P = c.projects.get(pid)
    if P is None or not on(c, P) or not c.obligations.is_operator(actor, channel):
        return
    stop = own_stop(c, pid, tid)
    ids = [d["decision_id"] for d in _asked(c, pid, tid) if d["status"] == "open"]
    if not ids and stop:
        why = (stop.get("evidence") or {}).get("why") or STUCK
        ids = [c.obligations.open_decision(
            pid, tid, KIND, f"{tid}: opened again after your stop ({stop['decision_id']})", evidence={"why": why},
            options=["go on", STOP], blocks=[tid])]
    # one that is answered already: the coordinator went down before the unblock that follows
    for did in (i for i in ids if (c.obligations.decision(i) or {}).get("status") == "open"):
        answered(c, P, c.obligations.answer(did, {"go_on": True, "option": "go on"}, actor, "operator",
                                            channel=channel))


# ---------------------------------------------------------------------------- the same failure twice

def streaks(runs: list) -> dict:
    """{row: how many gate runs it was red since it last passed, the last one included}."""
    out: dict = {}
    for row in (runs[-1]["red"] if runs else ()):
        out[row] = 0
        for r in reversed(runs):
            if row in r["passed"]:
                break
            out[row] += row in r["red"]          # a run that did not play it says nothing
    return out


def other_way(c, P, tid: str, runs=None) -> str:
    """The text for a session whose last gate was red on a row that was red in the run before it
    too ('' = none)."""
    if not on(c, P):
        return ""
    runs = gates(c.store, P.id, tid) if runs is None else runs
    again = {k: n for k, n in streaks(runs).items() if n >= 2}
    if not again:
        return ""
    row = max(again, key=again.get)
    first = [r for r in runs if row in r["red"]][-again[row]]["head"]
    try:
        tried = [s for _, s in P.ws.commits(first, runs[-1]["head"])
                 if "coordinator)" not in s][:TRIED] if first else []
    except Exception:                                            # noqa: BLE001 (a slot's commits)
        tried = []
    rows = "\n".join(f"- {k}: red in {n} gates, never green between them" for k, n in sorted(again.items())[:12])
    return (
        "\n## The same check failed again: change the approach\n" + rows + "\n"
        + ("Committed since it first failed, and it did not help:\n"
           + "\n".join(f"- {x[:160]}" for x in tried) + "\n" if tried else "")
        + "Do not try a variation of that. Before you change code again:\n"
          "1. Read what the row measures (its CALL and its raw lines) and follow the code it runs, "
          "from start to end.\n"
          "2. Write in the plan's notes the cause you now think it is, what shows it, and why the last "
          "change did not remove it.\n"
          "3. Prove that cause with the smallest check you can run yourself.\n"
          "4. Then fix it in a different way than the commits above.\n"
          "If the row itself is wrong, or the tools are, end your turn BLOCKED with what shows it. "
          "Never change what the row expects.\n")
