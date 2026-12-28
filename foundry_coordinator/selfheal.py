"""The self-repair sweep (SELF_DRIVING_PLAN part 2, 2026-10-28).

What the chat watch did by hand, inside the coordinator: once a minute per project,
bounded by [automation] self_heal_max_actions_per_task_per_day, every action a
`self_heal` event {rule, task, action, evidence, digest: true} (the daily digest
lists them). No model call is made here.

  1 dead_session    the store records an implementer / Lead session as running but
                    Kilo reports it missing or ended with an error for
                    self_heal_dead_session_minutes: the session is ended; an
                    implementer gets a free retry (_session_failed(free=True)); a
                    Lead call is failed uncounted, so the Lead starts a new call
                    (lead ses_e7f5e8ca1 died at 23:07 while the store said `created`;
                    case rc-f24672b33aef5998 waited for hours)
    1b orphan_session an implementer session the task no longer follows (not its
                    session_id / closeout_session), untouched 30 min: aborted in Kilo and
                    ended; the task is not touched (v0.180.6: the forced Kilo restart's
                    leftover AS-F30 turn held every prep landing for an hour)
  2 stuck_case      an open Lead case with no live call and no progress for
                    self_heal_stuck_case_minutes: cancelled with a note; the task then
                    follows the automation default (the engine detaches the case)
  3 fixed_release   a BLOCKED task whose blocker matches a signature a newer running
                    release fixes (FIXED_SIGNATURES), blocked before that release was
                    first seen running: re-verified once, no attempt charged
    3b upgrade_rerun  a BLOCKED task stopped by tooling (a tooling stop class, or the
                    review refusing a diff it could not fit) before the running release was
                    first seen: one free run on the new code per release, at most every
                    six hours, never while an owner decision is open
                    (self_heal_rerun_after_upgrade). Seven operator unblocks in the week
                    of 2026-11-14 read "Foundry <commit> is live: run it again".
    3c infra_case     a BLOCKED task whose open Lead case was opened on an infrastructure
                    fault the auto-heal knows (a slot push that timed out, no Studio, a
                    vanished gate runner) and has no call in flight: the case is cancelled
                    and the stop goes back to the auto-heal, which waits for the fault and
                    retries free (FIN-4a 2026-11-20: four hours in NEEDS_VICTOR)
  4 stale_lock      the gate runner lock with a dead pid, a studio_gate studio.lock
                    with no live runner, coordinator locks held by a task that can
                    hold nothing (stopped, no Lead call / check / run): released
    4b stale_playtest the workstation's Studio is in Play and nobody owns the playtest (no
                    gate runner, studio.lock, session Studio call, track lease, queued run,
                    Lead writer or owner reservation) for self_heal_stale_playtest_minutes:
                    stopped, the outcome recorded by the next sweep (POL-7 2026-11-18: a
                    timed-out gate's playtest ran for two hours)
  5 hold            a PAUSED task whose hold owner is gone or whose hold expired:
                    resumed. A PAUSED task with no owner for
                    self_heal_unowned_pause_hours: one operator notice (alert class
                    pause_forgotten); an unowned operator pause is never resumed
                    (HK-CLOSE1, "short hold ... resumed right after", paused 16 h)

Rule 6 (an operator unblock with reset resets EVERY budget counter) lives in
Coordinator.unblock; rule 3 backfills it for a block made by an older release.

Holds: task data `hold = {owner, reason, expires_ts, set_ts, actor}` set by
Coordinator.hold / pause(owner=, minutes=). Owner kinds checked here: `pid:<n>`,
`session:<id>`, `task:<project>/<task>`, `case:<id>`; others can be registered
with register_hold_owner(kind, fn) (fn(c, ref) -> alive?). An owner nobody can
check only expires.
"""

from __future__ import annotations

import json as _json
import os
import re
import time
from typing import Callable, Optional

from . import states as S

EVERY_S = 60.0
DAY_S = 86400.0

# blocker signature -> the release that fixes it. A BLOCKED task matching one, blocked
# before that release (or a newer one) was first seen running, is re-verified once.
FIXED_SIGNATURES = {
    # v0.155.1: an unblock with reset left the review budget used up
    "review_budget_after_reset": "0.155.1",
    # v0.152.2: a task's own leftover file failed coordinator.unrelated_preserved
    "unrelated_preserved_task_leftover": "0.152.2",
    # v0.155.0: au.gate_bound_to_head failed when only docs/progress / docs/memory / .plan moved
    "gate_binding_docs_only": "0.155.0",
}
SIGNATURE_PATTERNS = {
    "review_budget_after_reset": re.compile(r"review budget used", re.I),
    "unrelated_preserved_task_leftover": re.compile(
        r"unrelated_preserved|pre-existing uncommitted changes were modified", re.I),
    "gate_binding_docs_only": re.compile(r"gate_bound_to_head", re.I),
}

_OWNER_CHECKS: dict[str, Callable] = {}


def register_hold_owner(kind: str, fn: Callable) -> None:
    """Teach the sweep a hold owner kind: fn(coordinator, ref) -> True while the
    owner `kind:ref` is alive, False once it is gone (None = can't tell)."""
    _OWNER_CHECKS[str(kind)] = fn


def _vt(v: str) -> tuple:
    out = []
    for p in str(v or "").strip().lstrip("v").split("."):
        m = re.match(r"\d+", p)
        out.append(int(m.group(0)) if m else 0)
    return tuple(out + [0] * (3 - len(out)))


def _running_version() -> str:
    from . import __version__
    return __version__


def _setting(P, key):
    from .automation import get
    return get(P, key)


# ------------------------------------------------------------------ bookkeeping

def _now(c) -> float:
    """The coordinator's clock (its events are stamped with it): the daily caps compared
    event times with the wall clock, so under a test clock they depended on the hour."""
    clk = getattr(c, "clock", None)
    return float(clk()) if callable(clk) else time.time()


def _actions_today(c, pid: str, tid: str) -> int:
    return int(c.store.q("SELECT COUNT(*) AS n FROM events WHERE project_id=? AND task_id=? "
                         "AND kind='self_heal' AND ts>=?",
                         (pid, tid, _now(c) - DAY_S))[0]["n"] or 0)


def _allowed(c, P, tid: str) -> bool:
    cap = int(_setting(P, "self_heal_max_actions_per_task_per_day") or 0)
    if _actions_today(c, P.id, tid) < cap:
        return True
    if not c.store.q("SELECT 1 FROM events WHERE project_id=? AND task_id=? AND "
                     "kind='self_heal_exhausted' AND ts>=?", (P.id, tid, _now(c) - DAY_S)):
        c.store.event(P.id, tid, "self_heal_exhausted", detail={
            "task": tid, "cap": cap, "digest": True,
            "note": "self-repair cap reached for today; the task is left as it is"})
    return False


def _record(c, P, tid: str, rule: str, action: str, evidence: dict) -> dict:
    detail = {"rule": rule, "task": tid, "action": action, "evidence": evidence,
              "digest": True}
    c.store.event(P.id, tid, "self_heal", detail=detail)
    try:
        c.log(f"{P.id}/{tid}: self-heal {rule}: {action}")
    except Exception:                                            # noqa: BLE001
        pass
    return detail


# ------------------------------------------------------------------ entry point

def sweep(c, P, force: bool = False) -> list[dict]:
    """One bounded self-repair pass over project P (at most once a minute unless
    force). Never raises; returns the actions taken."""
    try:
        if not _setting(P, "self_heal"):
            return []
        last = c.__dict__.setdefault("_selfheal_at", {})
        now = c.clock()
        if not force and now - last.get(P.id, -1e18) < EVERY_S:
            return []
        last[P.id] = now
        note_version(c)
    except Exception as e:                                       # noqa: BLE001
        _log(c, f"{P.id}: self-heal sweep failed: {type(e).__name__}: {e}")
        return []
    out: list[dict] = []
    for name, fn in (("pending_abort", pending_aborts),
                     ("dead_session", dead_sessions), ("stuck_case", stuck_cases),
                     ("fixed_release", fixed_releases), ("upgrade_rerun", upgrade_reruns),
                     ("infra_case", infra_cases), ("stale_lock", stale_locks),
                     ("stale_playtest", stale_playtests), ("hold", holds)):
        try:
            out += fn(c, P) or []
        except Exception as e:                                   # noqa: BLE001
            _log(c, f"{P.id}: self-heal {name} failed: {type(e).__name__}: {e}")
    return out


def _log(c, msg: str) -> None:
    try:
        c.log(msg)
    except Exception:                                            # noqa: BLE001
        pass


# ------------------------------------------------------------------ 1 dead sessions

LIVE_SESSION_STATUSES = ("created", "prompted", "running", "busy")


def dead_sessions(c, P) -> list[dict]:
    from .lead import OPEN_STATES
    out = []
    now = c.clock()
    grace = float(_setting(P, "self_heal_dead_session_minutes") or 0) * 60
    seen = c.__dict__.setdefault("_selfheal_dead", {})
    q = ",".join("?" * len(LIVE_SESSION_STATUSES))
    rows = c.store.q(f"SELECT session_id FROM sessions WHERE project_id=? AND ended_ts IS NULL "
                     f"AND role IN ('implementer','lead') AND status IN ({q})",
                     (P.id, *LIVE_SESSION_STATUSES))
    L = c._lead_any() if rows else None
    for r in rows:
        sess = c.store.session(r["session_id"])
        if not sess:
            continue
        sid, tid = sess["session_id"], sess["task_id"]
        t = c.store.task(P.id, tid)
        if t is None:
            continue
        if sess["role"] == "implementer" and sid not in _task_sessions(t):
            rec = _orphan_session(c, P, t, sess, now)
            if rec:
                out.append(rec)
            continue
        if t["state"] in S.TERMINAL:
            continue
        case, act, directory = None, None, P.profile.workspace
        if sess["role"] == "lead":
            if L is None:
                continue
            d = sess.get("data") or {}
            case = L.case(d.get("case") or "")
            act = L._action(d.get("op") or "") if d.get("op") else None
            if not case or case["state"] not in OPEN_STATES or not act or \
                    act["status"] not in ("started", "uncertain"):
                continue
            directory = (act.get("detail") or {}).get("directory") or directory
        else:
            if t["state"] not in S.WRITING or t.get("session_id") != sid:
                continue             # not the task's live session: nothing waits on it
            directory = c.tracks.project_for(P, t).profile.workspace
        # Kilo is asked only about a session nothing touched for the grace period (the
        # engine polls a live one every tick and handles missing / error itself)
        marks = [sess.get("created_ts"), sess.get("prompt_ts")]
        if act is not None:
            ad = act.get("detail") or {}
            marks += [ad.get("prompt_ts"), ad.get("prompting_ts"), act.get("ts")]
        else:
            marks.append(t.get("updated_ts"))
        quiet = now - max(float(x or 0) for x in marks)
        if quiet < grace:
            continue
        try:
            st = P.client.state(sid, directory=directory,
                                since_ts=float(sess.get("prompt_ts") or 0))
        except Exception:                                        # noqa: BLE001
            continue                 # Kilo unreachable: an outage, not a dead session
        denied = bool(getattr(st, "denial", None))
        if st.status not in ("missing", "error") or denied:
            seen.pop(sid, None)
            continue
        # dead on two sweeps at least the grace period apart: a session the engine polls
        # in between is the engine's to handle (its own infra / retry accounting)
        first = seen.setdefault(sid, now)
        if now - first < grace:
            continue
        seen.pop(sid, None)
        if not _allowed(c, P, tid):
            continue
        why = (f"session {sid} is {st.status} in Kilo"
               + (f" ({str(st.error)[:200]})" if st.error else "")
               + f" while the store records it as {sess['status']}, quiet "
               f"{int(quiet // 60)} min")
        if sess["role"] == "lead":
            L._infra_refund(case, act["op_key"], f"self-heal: dead lead session: {why}")
            L._upd(act["op_key"], status="failed", result=f"self-heal: dead session: {why}"[:500])
            L._end_session(P, act["op_key"], "self_heal_dead")
            L._act(case, "self_heal", result=f"dead lead session ended: {why}"[:500],
                   detail={"op_key": act["op_key"], "session_id": sid}, actor="self_heal")
            out.append(_record(c, P, tid, "dead_session",
                               "ended the dead Lead session; the call is failed uncounted and "
                               "the Lead starts a new call",
                               {"session_id": sid, "case_id": case["case_id"],
                                "op_key": act["op_key"], "kilo": st.status,
                                "error": str(st.error or "")[:300],
                                "store_status": sess["status"]}))
            continue
        Pt = c.tracks.project_for(P, t)
        c._end_session(Pt, sid, "self_heal_dead")
        phase = "closeout" if t["state"] == S.CLOSING else "implement"
        c._session_failed(Pt, t, f"the session died ({why}); a fresh session continues "
                                 "from the recorded state (self-heal, no attempt charged)",
                          phase, free=True)
        out.append(_record(c, P, tid, "dead_session",
                           "ended the dead implementer session; free retry",
                           {"session_id": sid, "kilo": st.status, "phase": phase,
                            "error": str(st.error or "")[:300],
                            "store_status": sess["status"]}))
    return out


ORPHAN_QUIET_S = 1800


ABORT_TRIES = 20


def pending_aborts(c, P) -> list[dict]:
    """v0.181.115: retry each Kilo abort a pause / cancel could not get confirmed (a CLI
    has no Kilo password). Done once Kilo confirms or no longer has the session; given up
    after ABORT_TRIES sweeps."""
    out = []
    rows = c.store.q("SELECT key, value FROM meta WHERE key LIKE 'abort_pending:%'")
    for r in rows:
        sid = r["key"].split(":", 1)[1]
        try:
            d = _json.loads(r["value"] or "{}")
        except ValueError:
            d = {}
        if d.get("project") not in (None, P.id):
            continue
        directory = d.get("directory") or P.profile.workspace
        done, why = False, ""
        try:
            gone = getattr(P.client, "exists", None)
            if callable(gone) and not gone(sid, directory=directory):
                done, why = True, "no longer in Kilo"
            elif P.client.abort(sid, directory=directory):
                done, why = True, "aborted"
        except Exception as e:                                   # noqa: BLE001
            why = f"{type(e).__name__}: {e}"[:200]
        tries = int(d.get("tries") or 0) + 1
        if done or tries >= ABORT_TRIES:
            c.store.x("DELETE FROM meta WHERE key=?", (r["key"],))
            out.append(_record(c, P, d.get("task") or "", "pending_abort",
                               "aborted a session a pause / cancel left running" if done
                               else "gave up aborting a session", {
                                   "session_id": sid, "why": why, "tries": tries}))
        else:
            c.store.set_meta(r["key"], _json.dumps({**d, "tries": tries, "last": why}))
    return out


def _task_sessions(t: dict) -> set:
    """The sessions the engine still follows for a task: its session and its CLOSE session."""
    d = t.get("data") or {}
    return {x for x in (t.get("session_id"), d.get("closeout_session")) if x}


def _orphan_session(c, P, t: dict, sess: dict, now: float) -> Optional[dict]:
    """2026-11-02: the forced Kilo restart left 4 implementer turns (AS-A08, F29, F30, J06)
    'busy' in Kilo while their tasks moved on with new sessions. Nothing ended them, and the
    reopened AS-F30's leftover held every prep landing (prep_queue.safe_point asks Kilo) for
    an hour while 12 main sprints waited on the drain. A session the engine no longer
    follows, untouched for ORPHAN_QUIET_S, is aborted in Kilo (best effort) and ended."""
    sid, tid = sess["session_id"], t["task_id"]
    marks = [sess.get("created_ts"), sess.get("prompt_ts")]
    grace = float(_setting(P, "self_heal_dead_session_minutes") or 0) * 60
    quiet = now - max(float(x or 0) for x in marks)
    if quiet < max(ORPHAN_QUIET_S, grace) or not _allowed(c, P, tid):
        return None
    Pt = c.tracks.project_for(P, t)
    aborted = False
    for d in dict.fromkeys([Pt.profile.workspace, P.profile.workspace]):
        try:
            if P.client.abort(sid, directory=d):
                aborted = True
                break
        except Exception:                                        # noqa: BLE001
            continue
    if not aborted:                              # pending_aborts() goes on trying
        c.store.set_meta(f"abort_pending:{sid}", _json.dumps(
            {"project": P.id, "task": tid, "directory": Pt.profile.workspace,
             "why": "self_heal_orphan", "ts": now, "tries": 0}))
    c._end_session(Pt, sid, "self_heal_orphan")
    return _record(c, P, tid, "orphan_session",
                   "ended an implementer session the task no longer follows ("
                   + ("aborted in Kilo)" if aborted else "not aborted yet: the stop is tried again)"),
                   {"session_id": sid, "task_state": t["state"],
                    "task_session": t.get("session_id") or "", "store_status": sess["status"],
                    "quiet_min": int(quiet // 60), "aborted": aborted})


# ------------------------------------------------------------------ 2 stuck Lead cases

STUCK_CASE_STATES = ("DIAGNOSING", "REPAIRING", "DEFERRED", "RESUMING")


def stuck_cases(c, P) -> list[dict]:
    L = c._lead_any()
    if L is None:
        return []
    out = []
    now = c.clock()
    limit = float(_setting(P, "self_heal_stuck_case_minutes") or 0) * 60
    if not limit:
        return []
    proj = c.store.project(P.id)
    if proj and proj.get("paused"):
        return []                    # a paused project starts no lead call: not stuck
    watch = c.__dict__.setdefault("_selfheal_case_watch", {})
    q = ",".join("?" * len(STUCK_CASE_STATES))
    rows = c.store.q(f"SELECT case_id FROM recovery_cases WHERE project_id=? AND "
                     f"state IN ({q}) AND COALESCE(paused,0)=0", (P.id, *STUCK_CASE_STATES))
    for r in rows:
        case = L.case(r["case_id"])
        if not case:
            continue
        cid, tid = case["case_id"], case["task_id"]
        if L._open_call(cid, "lead_call") or L._open_call(cid, "repair_session") or \
                L._open_call(cid, "track_repair"):
            continue                 # a call is live (rule 1 ends it if it is dead)
        if case["state"] == "DEFERRED" and float(case.get("next_check_ts") or 0) > now:
            continue
        acts = L.actions(cid)
        last = max([float(case.get("updated_ts") or 0), float(case.get("created_ts") or 0)]
                   + [float(a.get("ts") or 0) for a in acts])
        # stuck = this sweep has watched it sit with no call and no new action for the
        # whole period (a clock jump or a just-passed DEFERRED check is not "stuck")
        marker = (case["state"], len(acts), last)
        obs = watch.get(cid)
        if obs is None or obs[1] != marker:
            watch[cid] = (now, marker)
            continue
        if now - last < limit or now - obs[0] < limit:
            continue
        held = _ws_lock_held_by_other(c, P, tid)
        if held:
            continue                 # waiting for the workspace: not stuck
        if not _allowed(c, P, tid):
            continue
        note = (f"self-heal: the Lead case had no live call and no progress for "
                f"{int((now - obs[0]) // 60)} min ({case['state']}); cancelled, the task "
                f"follows the automation default")
        watch.pop(cid, None)
        L.cancel(cid, note, actor="self_heal", P=P)
        out.append(_record(c, P, tid, "stuck_case", "cancelled the stuck Lead case",
                           {"case_id": cid, "state": case["state"],
                            "idle_minutes": int((now - last) // 60)}))
    return out


def _ws_lock_held_by_other(c, P, tid: str) -> str:
    # a track task's Lead waits for its track worktree's lock, not the main checkout's
    # (2026-11-08: VR-AS09's case waited for vr-a's lock, held by VR-AS08, and was
    # cancelled as stuck)
    try:
        TP = c.tracks.project_for(P, {"task_id": tid})
    except Exception:                                            # noqa: BLE001
        TP = P
    try:
        mine = set(c._workspace_locks(P)) | set(c._workspace_locks(TP))
    except Exception:                                            # noqa: BLE001
        return ""
    for lk in c.store.locks():
        if lk["resource"] in mine and (lk["project_id"], lk["task_id"]) != (P.id, tid):
            return f"{lk['project_id']}/{lk['task_id']}"
    return ""


# ------------------------------------------------------------------ 3 fixed by a release

VERSIONS_META = "self_heal_versions"


def note_version(c) -> dict:
    """{version: first time this coordinator was seen running it} (store meta)."""
    import json
    try:
        reg = json.loads(c.store.meta(VERSIONS_META) or "{}")
    except ValueError:
        reg = {}
    v = _running_version()
    if v not in reg:
        reg[v] = time.time()
        c.store.set_meta(VERSIONS_META, json.dumps(reg, sort_keys=True))
    return reg


def fix_deploy_ts(c, fixed_in: str) -> Optional[float]:
    """When a release >= fixed_in was first seen running (None: never, or the running
    release is older)."""
    if _vt(_running_version()) < _vt(fixed_in):
        return None
    reg = note_version(c)
    ts = [float(t) for v, t in reg.items() if _vt(v) >= _vt(fixed_in)]
    return min(ts) if ts else None


def _episode(hist: list) -> tuple[float, list]:
    """(ts the task entered its current BLOCKED stretch, the transitions since)."""
    start = None
    for i in range(len(hist) - 1, -1, -1):
        h = hist[i]
        if h["to_state"] == S.BLOCKED and h["from_state"] != S.BLOCKED:
            start = i
            break
        if h["to_state"] != S.BLOCKED:
            break
    if start is None:
        return 0.0, []
    return float(hist[start]["ts"] or 0), hist[start:]


def _block_texts(c, P, t: dict, episode: list) -> str:
    d = t.get("data") or {}
    parts = [str(t.get("blocker") or ""), str(d.get("blocker_class") or ""),
             str((d.get("lead_trigger") or {}).get("reason") or "")]
    parts += [str(x) for x in (d.get("findings") or [])[:20]]
    for h in episode:
        ev = h.get("evidence") or {}
        parts += [str(ev.get("blocker") or ""), str(ev.get("reason") or ""),
                  str(ev.get("blocker_class") or "")]
    L = c._lead_any()
    if L is not None and episode:
        since = float(episode[0]["ts"] or 0) - 5
        for case in L.cases(P.id, t["task_id"]):
            if float(case.get("created_ts") or 0) >= since:
                parts.append(str((case.get("trigger") or {}).get("reason") or ""))
    return "\n".join(p for p in parts if p)


def _last_reset_unblock(hist: list, before: float) -> Optional[tuple[int, dict]]:
    for i in range(len(hist) - 1, -1, -1):
        h = hist[i]
        if float(h["ts"] or 0) > before:
            continue
        if h["to_state"] == S.READY and (h.get("evidence") or {}).get("reset_attempts"):
            return i, h
    return None


def signatures(c, P, t: dict, hist: list, episode: list) -> list[str]:
    text = _block_texts(c, P, t, episode)
    out = []
    for sig, rx in SIGNATURE_PATTERNS.items():
        if sig not in FIXED_SIGNATURES or not rx.search(text):
            continue
        if sig == "review_budget_after_reset" and episode and \
                _last_reset_unblock(hist, float(episode[0]["ts"] or 0)) is None:
            continue                 # a budget used up with no reset before it: not this bug
        out.append(sig)
    return out


def _backfill_reset(c, P, t: dict, hist: list, before: float) -> list[str]:
    """Re-apply the operator's last reset unblock to every budget counter as it stood
    at that unblock (what rule 6 / v0.155.1 do at unblock time). Returns the counters
    authorized."""
    from .obligations import AUTH_PREFIX, LIMITS, LedgerRefused
    got = _last_reset_unblock(hist, before)
    if got is None:
        return []
    idx, h = got
    tid, done = t["task_id"], []
    rows = [r for r in c.obligations.ledger(P.id, tid) if float(r["ts"] or 0) <= float(h["ts"])]
    for counter in dict.fromkeys(v[0] for v in LIMITS.values()):
        used = sum(int(r["delta"]) for r in rows if r["counter"] == counter)
        auth = sum(int(r["delta"]) for r in rows if r["counter"] == AUTH_PREFIX + counter)
        n = used - auth
        if n <= 0:
            continue
        try:
            c.obligations.authorize(P.id, tid, counter, n,
                                    f"self-heal: backfilled reset of unblock #{idx}",
                                    h.get("actor") or "operator", f"unblock:{idx}")
            done.append(counter)
        except LedgerRefused:
            pass                     # that unblock already authorized this counter
    return done


def _owners_stop(c, P, tid: str) -> bool:
    """The owner said stop, or is asked whether it goes on (progress_limits.py)."""
    from . import progress_limits
    return bool(progress_limits.waits(c, P.id, tid))


def fixed_releases(c, P) -> list[dict]:
    if not _setting(P, "self_heal_reverify_fixed"):
        return []
    out = []
    for t in c.store.tasks(P.id):
        if t["state"] != S.BLOCKED:
            continue
        d = t.get("data") or {}
        if d.get("auto_heal") or _owners_stop(c, P, t["task_id"]):
            continue                 # a scheduled auto-heal retry owns it, or the owner's word holds
        hist = c.store.history(P.id, t["task_id"])
        block_ts, episode = _episode(hist)
        if not episode:
            continue
        done = dict(d.get("self_heal_fixed") or {})
        for sig in signatures(c, P, t, hist, episode):
            if sig in done:
                continue
            dep = fix_deploy_ts(c, FIXED_SIGNATURES[sig])
            if dep is None or block_ts >= dep:
                continue
            if not _allowed(c, P, t["task_id"]):
                break
            res = _reverify(c, P, t, sig, hist, block_ts)
            if res:
                out.append(res)
            break
    return out


def _reverify(c, P, t: dict, sig: str, hist: list, block_ts: float) -> Optional[dict]:
    pid, tid = P.id, t["task_id"]
    Pt = c.tracks.project_for(P, t)
    try:
        head = Pt.ws.head()
        pending = [p for x, p in Pt.ws.status() if str(x).strip() != "??"]
    except Exception:                                            # noqa: BLE001
        head, pending = "", ["?"]
    target = S.READY
    if head and t.get("base_sha") and head != t["base_sha"] and not pending:
        if c._acquire(Pt, t, c._workspace_locks(Pt)):
            return None              # another writer holds the workspace: next sweep
        target = S.VERIFYING
    fixed_in = FIXED_SIGNATURES[sig]
    data = dict(t.get("data") or {})
    authorized = []
    if sig == "review_budget_after_reset" and c._lc(P, "obligations"):
        authorized = _backfill_reset(c, P, t, hist, block_ts)
    case_id = data.get("recovery_case")
    if case_id:
        L = c._lead_any()
        if L is not None:
            L.cancel(case_id, f"self-heal: the blocker ({sig}) is fixed in v{fixed_in}",
                     actor="self_heal", P=P)
    ids = list((data.get("decision_wait") or {}).get("ids") or [])
    stop = (data.get("lc_stop") or {}).get("decision_id")
    for did in ids:
        _withdraw(c, pid, tid, did, "open", f"self-heal: the blocker ({sig}) is fixed in "
                                            f"v{fixed_in}")
    if stop:
        _withdraw(c, pid, tid, stop, "answered", f"self-heal: the stop was over a blocker "
                                                  f"({sig}) fixed in v{fixed_in}")
    for k in ("question", "decision_wait", "readiness_block", "readiness", "blocker_class",
              getattr(c, "LC_PENDING", "lc_pending_continuation"), "lc_stop",
              "recovery_case", "lead_trigger"):
        data.pop(k, None)
    data["self_heal_fixed"] = {**(data.get("self_heal_fixed") or {}), sig: time.time()}
    data["free_retry"] = True
    res = (f"self-heal: the blocker matches {sig}, fixed in v{fixed_in} (running "
           f"v{_running_version()}); "
           + ("verifying the same head again" if target == S.VERIFYING else
              "a free retry") + " (no attempt charged)")
    ev = {"resolution": res, "self_heal": sig}
    if target == S.VERIFYING:
        ev["decision_id"] = f"self_heal:{sig}"
    c.store.transition(pid, tid, target, ev, actor="self_heal", data=data,
                       data_was=t.get("data"), next_action=res[:500])
    return _record(c, P, tid, "fixed_release", f"re-verify ({target})",
                   {"signature": sig, "fixed_in": fixed_in, "running": _running_version(),
                    "blocked_ts": block_ts, "blocker": str(t.get("blocker") or "")[:300],
                    "authorized": authorized, "case_cancelled": case_id or ""})


def _withdraw(c, pid, tid, did: str, status: str, reason: str) -> None:
    try:
        if c.store.q("SELECT 1 FROM decisions WHERE decision_id=? AND status=?",
                     (did, status)):
            c.store.x("UPDATE decisions SET status='withdrawn' WHERE decision_id=? AND status=?",
                      (did, status))
            c.store.event(pid, tid, "decision_withdrawn", detail={
                "decision_id": did, "by": "self_heal", "reason": reason})
    except Exception:                                            # noqa: BLE001
        pass                         # no decisions table ([lifecycle] off)


# ------------------------------------------------------------------ 3b re-run after an upgrade

UPGRADE_RERUN_GAP_S = 6 * 3600.0
# stops that carry no class but are the coordinator's own limit: the review refusing a diff
# it could not fit in a packet (POL-7, LOB-1b, FIN-5a1 11-17; FIN-4a 11-21)
RERUN_TEXT = re.compile(r"insufficiently inspected:", re.I)
# classes a new release cannot change: a budget or time limit (their own rules), and
# stops that are the sprint's own work
NOT_TOOLING = ("task_minutes", "build_stalled", "review_blocked", "fast_lane_red_gates",
               "findings_clash")


def first_stop(c, P, t: dict, episode: list) -> dict:
    """{"class", "reason"} of what first stopped the task in its current BLOCKED stretch:
    the first Lead case of the stretch (later ones are opened on the decisions that follow
    it), else the transition's own evidence."""
    d = t.get("data") or {}
    ev = (episode[0].get("evidence") or {}) if episode else {}
    trig: dict = {}
    L = c._lead_any()
    if L is not None and episode:
        since = float(episode[0]["ts"] or 0) - 5
        cases = sorted((x for x in L.cases(P.id, t["task_id"])
                        if float(x.get("created_ts") or 0) >= since),
                       key=lambda x: float(x.get("created_ts") or 0))
        if cases:
            trig = dict(cases[0].get("trigger") or {})
    if not trig:
        trig = dict(d.get("lead_trigger") or {})
    return {"class": str(trig.get("class") or ev.get("blocker_class")
                         or d.get("blocker_class") or ""),
            "reason": str(trig.get("reason") or ev.get("blocker") or ev.get("reason")
                          or t.get("blocker") or "")}


def tooling_stop(stop: dict) -> bool:
    from .decision_policy import BUDGET_TRIGGERS, TOOLING_TRIGGERS
    cls = str(stop.get("class") or "")
    if cls in BUDGET_TRIGGERS or cls in NOT_TOOLING or cls.startswith("decision_"):
        return False
    if cls and cls.startswith(TOOLING_TRIGGERS):
        return True
    return bool(RERUN_TEXT.search(str(stop.get("reason") or "")))


def _owner_decision_open(c, P, tid: str) -> str:
    """The open decision that is the owner's to answer ('' = none): a re-run never
    overtakes a product question or something only a person can do."""
    try:
        from . import decision_policy as DP
        for d in c.obligations.active_decisions(P.id, tid):
            if d.get("status") == "open" and \
                    DP.decision_category(d) in (DP.PRODUCT, DP.USER_ACTION):
                return str(d.get("decision_id") or "?")
    except Exception:                                            # noqa: BLE001
        return ""
    return ""


def _rerun(c, P, t: dict, why: str, mark: dict, ref: str,
           data_extra: Optional[dict] = None) -> Optional[tuple]:
    """Release a BLOCKED task for one free run: its open Lead case is cancelled, the
    decisions it waited on withdrawn, and it goes to VERIFYING at the same head (committed
    work, clean tree) or READY with a free retry. (target, cancelled case id), or None
    when another writer holds the workspace (next sweep)."""
    pid, tid = P.id, t["task_id"]
    Pt = c.tracks.project_for(P, t)
    try:
        head = Pt.ws.head()
        pending = [p for x, p in Pt.ws.status() if str(x).strip() != "??"]
    except Exception:                                            # noqa: BLE001
        head, pending = "", ["?"]
    target = S.READY
    if head and t.get("base_sha") and head != t["base_sha"] and not pending:
        if c._acquire(Pt, t, c._workspace_locks(Pt)):
            return None
        target = S.VERIFYING
    data = dict(t.get("data") or {})
    case_id = data.get("recovery_case")
    if case_id:
        L = c._lead_any()
        if L is not None:
            L.cancel(case_id, f"self-heal: {why}", actor="self_heal", P=P)
    for did in list((data.get("decision_wait") or {}).get("ids") or []):
        _withdraw(c, pid, tid, did, "open", f"self-heal: {why}")
    stop = (data.get("lc_stop") or {}).get("decision_id")
    if stop:
        _withdraw(c, pid, tid, stop, "answered", f"self-heal: {why}")
    for k in ("question", "decision_wait", "readiness_block", "readiness", "blocker_class",
              getattr(c, "LC_PENDING", "lc_pending_continuation"), "lc_stop",
              "recovery_case", "lead_trigger"):
        data.pop(k, None)
    data.update(mark)
    data.update(data_extra or {})
    data["free_retry"] = True
    res = (f"self-heal: {why}; "
           + ("verifying the same head again" if target == S.VERIFYING else "a free retry")
           + " (no attempt charged)")
    ev = {"resolution": res, "self_heal": ref}
    if target == S.VERIFYING:
        ev["decision_id"] = f"self_heal:{ref}"
    c.store.transition(pid, tid, target, ev, actor="self_heal", data=data,
                       data_was=t.get("data"), next_action=res[:500])
    return target, str(case_id or "")


def upgrade_reruns(c, P) -> list[dict]:
    if not _setting(P, "self_heal_rerun_after_upgrade"):
        return []
    proj = c.store.project(P.id)
    if proj and proj.get("paused"):
        # v0.181.389: a paused project moves no sprint. Nothing is marked as done, so the
        # reruns come with the first look after it goes on
        return []
    reg = note_version(c)
    v = _running_version()
    if len(reg) < 2 or v not in reg:
        return []                    # the only release this store ever ran: not an upgrade
    first = float(reg[v])
    now = time.time()
    out = []
    for t in c.store.tasks(P.id):
        if t["state"] != S.BLOCKED:
            continue
        d = t.get("data") or {}
        if d.get("auto_heal") or d.get("hold") or _owners_stop(c, P, t["task_id"]):
            continue
        done = dict(d.get("self_heal_upgrade") or {})
        if v in done or (done and now - max(float(x) for x in done.values())
                         < UPGRADE_RERUN_GAP_S):
            continue
        tid = t["task_id"]
        hist = c.store.history(P.id, tid)
        block_ts, episode = _episode(hist)
        if not episode or block_ts >= first:
            continue                 # it stopped on this release: nothing new to try
        stop = first_stop(c, P, t, episode)
        if not tooling_stop(stop) or _owner_decision_open(c, P, tid):
            continue
        if _task_busy(c, P, t) or not _allowed(c, P, tid):
            continue
        got = _rerun(c, P, t, f"v{v} runs now and this stopped on tooling under an older "
                              f"release ({stop['class'] or 'review refusal'}): one run on the "
                              f"new code", {"self_heal_upgrade": {**done, v: now}},
                     f"upgrade:{v}")
        if got is None:
            continue
        out.append(_record(c, P, tid, "upgrade_rerun", f"re-run ({got[0]})",
                           {"running": v, "first_seen": first, "blocked_ts": block_ts,
                            "class": stop["class"], "reason": stop["reason"][:300],
                            "case_cancelled": got[1]}))
    return out


# ------------------------------------------------------------------ 3c infrastructure cases

INFRA_CASE_QUIET_S = 300.0           # a case this long without a call in flight


def infra_cases(c, P) -> list[dict]:
    from . import autoheal
    from .automation import get as auto_get
    L = c._lead_any()
    if L is None:
        return []
    from .lead import OPEN_STATES
    out = []
    now = c.clock()
    for t in c.store.tasks(P.id):
        d = t.get("data") or {}
        if t["state"] != S.BLOCKED or d.get("auto_heal") or d.get("hold") \
                or not d.get("recovery_case"):
            continue
        tid = t["task_id"]
        case = L.case(str(d["recovery_case"]))
        if not case or case["state"] not in OPEN_STATES or case.get("paused"):
            continue
        trig = case.get("trigger") or {}
        cls, reason = str(trig.get("class") or ""), str(trig.get("reason") or "")
        got = autoheal.plan(cls, reason)
        if got is None:
            continue
        sig, action = got
        if now - float(case.get("state_ts") or case.get("updated_ts") or now) < INFRA_CASE_QUIET_S:
            continue
        try:
            if any(a.get("status") in ("started", "uncertain") for a in L.actions(case["case_id"])):
                continue             # a call is in flight: its answer comes first
        except Exception:                                        # noqa: BLE001
            continue
        retries = int(auto_get(P, "auto_heal_retries") or 0)
        rkey = f"{cls}|{sig}"
        recent = [float(x) for x in (d.get("auto_heal_recent") or {}).get(rkey) or []
                  if now - float(x) < autoheal.RECENT_WINDOW_S]
        if retries <= 0 or len(recent) >= retries * autoheal.RECENT_PER_RETRY:
            continue                 # it was retried enough for now: the Lead keeps it
        if _owner_decision_open(c, P, tid) or _task_busy(c, P, t) or not _allowed(c, P, tid):
            continue
        blocker = (f"auto-heal ({sig}): the Lead case was opened on an infrastructure fault; "
                   + ("re-running the gate/checks" if action == "verify"
                      else "restarting the session (no attempt charged)")
                   + f" once it is gone; was: {reason}")[:1000]
        why = f"the stop was infrastructure ({sig}), not the sprint's work"
        L.cancel(case["case_id"], f"self-heal: {why}", actor="self_heal", P=P)
        data = dict((c.store.task(P.id, tid) or t).get("data") or {})
        for did in list((data.get("decision_wait") or {}).get("ids") or []):
            _withdraw(c, P.id, tid, did, "open", f"self-heal: {why}")
        for k in ("question", "decision_wait", "blocker_class", "lc_stop", "recovery_case",
                  "lead_trigger", getattr(c, "LC_PENDING", "lc_pending_continuation")):
            data.pop(k, None)
        data["auto_heal_recent"] = {**(data.get("auto_heal_recent") or {}), rkey: recent + [now]}
        data["auto_heal"] = {"key": f"case|{cls}|{sig}", "n": len(recent) + 1, "action": action,
                             "signature": sig, "class": cls, "retry_at": now,
                             "blocker": blocker, "reason": reason[:500],
                             "verification_id": t.get("verification_id") or "",
                             "from_case": case["case_id"]}
        c.store.update_task(P.id, tid, blocker=blocker, data=data, next_action=blocker[:500])
        out.append(_record(c, P, tid, "infra_case", "handed the stop back to the auto-heal",
                           {"case_id": case["case_id"], "case_state": case["state"],
                            "signature": sig, "class": cls, "reason": reason[:300]}))
    return out


# ------------------------------------------------------------------ 4 stale locks

# a task in these states holds nothing (a Lead call, a check or a run aside)
LOCKLESS_STATES = (S.COMPLETE, S.CANCELLED, S.FAILED, S.BLOCKED, S.QUEUED)


def _task_busy(c, P, t: dict) -> str:
    """Why the task may legitimately hold a lock right now ('' = it can't)."""
    tid = t["task_id"]
    try:
        if any(j["key"][:2] == (P.id, tid) for j in c.bg_checks.running()):
            return "a background check runs"
    except Exception:                                            # noqa: BLE001
        pass
    if ((t.get("data") or {}).get("fast_lane") or {}).get("run"):
        return "a fast-lane gate run"
    try:
        if c.studio_calls.active(P, tid):
            return "a scripted Studio run"
    except Exception:                                            # noqa: BLE001
        pass
    L = c._lead_any()
    if L is not None:
        case = L.active_case(P.id, tid)
        if case and (L._open_call(case["case_id"], "lead_call") or
                     L._open_call(case["case_id"], "repair_session") or
                     L._open_call(case["case_id"], "track_repair")):
            return "a Lead call"
    return ""


def _paused_idle(c, P, t: dict) -> bool:
    """A PAUSED task whose session finished its turn holds nothing: resume takes the
    locks back (engine.resume re-acquires them before it continues the session).
    2026-10-28: a paused GF-GATE1 kept the main-checkout lock for good after its session
    went idle, so the prep queue never reached a safe point."""
    if t["state"] != S.PAUSED:
        return False
    sid = (t.get("data") or {}).get("resume_session") or t.get("session_id")
    if not sid:
        return True
    try:
        st = P.client.state(sid, directory=c.tracks.project_for(P, t).profile.workspace,
                            since_ts=0)
    except Exception:                                            # noqa: BLE001
        return False                 # Kilo unreachable: unknown, keep the locks
    return st.status != "busy"


def stale_locks(c, P) -> list[dict]:
    from .autoheal import _read_json, clear_stale_runner_lock, pid_alive, runner_lock_path
    out = []
    grace = float(_setting(P, "self_heal_stale_lock_minutes") or 0) * 60
    wall = time.time()
    # a) the studio_gate runner lock with a dead pid
    p = runner_lock_path(P.profile.workspace)
    cur = _read_json(p)
    if isinstance(cur, dict) and int(cur.get("pid") or 0) > 0 and \
            not pid_alive(cur.get("pid")):
        try:
            age = wall - os.path.getmtime(p)
        except OSError:
            age = 0
        tid = str(cur.get("sprint") or "") or "-"
        if age >= grace and _allowed(c, P, tid):
            r = clear_stale_runner_lock(P.profile.workspace)
            if r.get("cleared"):
                out.append(_record(c, P, tid, "stale_lock", "released the gate runner lock",
                                   {"lock": p, "pid": r.get("pid"), "age_s": int(age),
                                    "why": "its pid is dead"}))
    # b) a studio_gate studio.lock with no live runner (other holders: _orphan_studio_lock)
    holder_fn = getattr(P.adapter, "studio_lock_holder", None)
    if callable(holder_fn):
        h = holder_fn()
        if h and str(h.get("owner") or "").startswith("studio_gate") and \
                float(h.get("age_s") or 0) >= grace:
            cur = _read_json(p)
            live = isinstance(cur, dict) and cur.get("pid") and pid_alive(cur.get("pid"))
            tid = str(h.get("sprint") or "") or "-"
            t = c.store.task(P.id, tid) if tid != "-" else None
            busy = _task_busy(c, P, t) if t else ""
            if not live and not busy and _allowed(c, P, tid) and P.adapter.release_studio_lock(h):
                out.append(_record(c, P, tid, "stale_lock",
                                   "released the studio_gate studio.lock",
                                   {"line": h.get("line"), "age_s": int(h.get("age_s") or 0),
                                    "why": "no live gate runner and no run of the task"}))
    # c) coordinator locks held by a task that can hold nothing
    by_task: dict = {}
    for lk in c.store.locks():
        if lk["project_id"] != P.id or wall - float(lk.get("acquired_ts") or wall) < grace:
            continue
        by_task.setdefault(lk["task_id"], []).append(lk["resource"])
    for tid, res in by_task.items():
        t = c.store.task(P.id, tid)
        if t is None or (t["state"] not in LOCKLESS_STATES and not _paused_idle(c, P, t)):
            continue                 # a track lease / a live state: not ours to judge
        if t["state"] == S.PAUSED and (t.get("data") or {}).get("usage_hold"):
            continue                 # v0.181.403: its session goes on in this checkout
        if _task_busy(c, P, t) or not _allowed(c, P, tid):
            continue
        if t["state"] == S.BLOCKED and all(str(r).split("#", 1)[0] == "gpu" for r in res):
            try:
                kept = c._main_pause_is_automatic(P, t)
            except Exception:                                     # noqa: BLE001
                kept = False
            if kept:
                continue             # its decision answers itself soon: it keeps Strata (v0.180.4)
        c.store.release(P.id, tid, res)
        try:
            c._journal_locks(P, t, [r for r in res if not r.startswith("writer:")], "release")
        except Exception:                                        # noqa: BLE001
            pass
        out.append(_record(c, P, tid, "stale_lock", "released coordinator locks",
                           {"resources": res, "state": t["state"],
                            "why": "the task has no live session, check or run"}))
    return out


# ------------------------------------------------------------------ 4b stale playtest
# 2026-11-18 POL-7, twice: a gate that timed out left its playtest running for one to two
# hours (13:18 until the operator stopped it at 15:3x). Every stop of a leftover playtest was
# tied to something else happening: a gate being killed (and only if its last status.json
# said `playing`, which is false while the playtest is still starting), or the next gate
# finding it. A studio.lock kept "while Studio is in Play" was dropped at its cap and the
# playtest played on. This rule asks Studio itself.

STALE_PLAYTEST_PROBE_S = 300.0      # how often a Studio nobody owns is asked for its mode
STALE_PLAYTEST_MAX_STOPS = 3        # stop requests for one leftover playtest, then a notice
STALE_PLAYTEST_LEFT_BY = ("studio_calls_started", "studio_calls_stopped", "studio_lock_keep_cap",
                          "studio_lock_released", "bot_matches_done", "bot_matches_error",
                          "fast_lane_gate_started", "fast_lane_gate_stopped",
                          "fast_lane_runner_dead")


def studio_owner(c, P) -> str:
    """Who may be running a playtest in the workstation's Studio right now ('' = nobody the
    coordinator knows of): the owner's reservation, a live gate runner, a main session that
    called a Studio tool within [automation] studio_idle_minutes, a studio.lock (whoever holds
    it; the lock rules above release an orphaned one), a track's Studio lease, a scripted run
    that is queued or running on the workstation, or a write-access Lead call in flight."""
    from . import studio_reserve
    r = studio_reserve.get(c.store, P.id, c.clock())
    if r:
        return studio_reserve.note(r)
    res = getattr(getattr(c, "tracks", None), "resources", None)
    if res is not None:
        why = res.studio_in_use(P)
        if why:
            return why
        lease = res.lease(P)
        if lease:
            return f"Studio is leased to {lease.get('owner') or 'a track'}"
    holder_fn = getattr(P.adapter, "studio_lock_holder", None)
    h = holder_fn() if callable(holder_fn) else None
    if h:
        return f"studio.lock is held: {str(h.get('line') or '')[:160]}"
    for t in c.store.tasks(P.id):
        tid = t["task_id"]
        if t["state"] in S.TERMINAL:
            continue
        try:
            from . import slots
            if slots.slot_for(c, c.tracks.project_for(P, t)) is not None:
                continue                 # its Studio is its slot's, never the workstation's
        except Exception:                                         # noqa: BLE001
            pass
        if c.studio_calls.running(P, tid):
            return f"{tid} has a scripted Studio run queued or running"
        if (t.get("data") or {}).get("recovery_case") and c._lead_writer_open(P, tid):
            return f"{tid}'s Lead has a write-access call in flight"
    return ""


def _stop_log(c, P) -> str:
    return os.path.join(str(getattr(c, "state_dir", "") or "."), f"stop-playtest-{P.id}.log")


def _stop_output(c, P) -> str:
    try:
        with open(_stop_log(c, P), encoding="utf-8", errors="replace") as f:
            return " ".join(f.read().split())[-300:]
    except OSError:
        return ""


def _stop_playtest(c, P) -> str:
    """Ask Studio to stop its playtest ('' = asked; the command's line goes to _stop_log)."""
    from .autoheal import stop_playtest
    return stop_playtest(P, log=_stop_log(c, P))


def stale_playtests(c, P) -> list[dict]:
    """The workstation's Studio is in Play and nobody owns the playtest (studio_owner) for
    [automation] self_heal_stale_playtest_minutes (0 = off): it is stopped, with a
    `self_heal` event naming the task whose run most likely left it. The next sweep asks
    Studio again and records what came of the stop (`stale_playtest_stopped`); a playtest
    still running after STALE_PLAYTEST_MAX_STOPS requests raises one operator notice (alert
    class watch). An owner showing up at any point ends the watch: the playtest is theirs.
    Studio is asked every STALE_PLAYTEST_PROBE_S while nobody owns it, and every sweep once
    it was seen in Play. The times live in memory: a restart starts them again."""
    mem = c.__dict__.setdefault("_stale_playtest", {})
    mins = float(_setting(P, "self_heal_stale_playtest_minutes") or 0)
    probe = getattr(P.adapter, "studio_in_play", None)
    if mins <= 0 or not callable(probe):
        mem.pop(P.id, None)
        return []
    try:
        from . import slots
        if slots.slot_for(c, P) is not None:
            return []                    # [studio] main_slot: the main Studio is a slot's
    except Exception:                                             # noqa: BLE001
        pass
    st = mem.setdefault(P.id, {})
    now = c.clock()
    owner = studio_owner(c, P)
    if owner:
        st.clear()
        st["owner"] = owner
        return []
    st.pop("owner", None)
    if st.get("first") is None and now - st.get("probed", -1e18) < STALE_PLAYTEST_PROBE_S:
        return []
    st["probed"] = now
    try:
        playing = probe()
    except Exception:                                             # noqa: BLE001
        playing = None
    if playing is not True:
        if playing is False:
            if st.get("stops"):
                c.store.event(P.id, st.get("tid") or "-", "stale_playtest_stopped", detail={
                    "task": st.get("tid") or "-", "stop_requests": st["stops"], "digest": True,
                    "output": _stop_output(c, P),
                    "in_play_minutes": int((now - st["first"]) / 60)})
            st.clear()
            st["probed"] = now
        return []                        # None: Studio gave no answer; ask again next sweep
    if st.get("first") is None:
        st.update(first=now, stops=0)
        return []
    if not st["stops"] and now - st["first"] < mins * 60:
        return []
    kept = int((now - st["first"]) / 60)
    if st["stops"] >= STALE_PLAYTEST_MAX_STOPS:
        if not st.get("noticed"):
            st["noticed"] = True
            tid = st.get("tid") or "-"
            text = (f"Studio has been in Play for {kept} min with no gate, session or "
                    f"reservation behind it, and {st['stops']} stop requests did not end it"
                    + (f" (last answer: {_stop_output(c, P)})" if _stop_output(c, P) else "")
                    + ". Stop the playtest in Studio; gates on the workstation will fail "
                      "until then.")
            c.store.event(P.id, tid, "operator_notice", detail={
                "text": text, "kind": "stale_playtest", "alert_class": "watch",
                "title": "a leftover playtest would not stop", "task_id": tid})
        return []
    if "tid" not in st:
        q = ",".join("?" * len(STALE_PLAYTEST_LEFT_BY))
        last = c.store.q(f"SELECT task_id, kind, ts FROM events WHERE project_id=? AND kind IN "
                         f"({q}) AND task_id<>'' ORDER BY id DESC LIMIT 1",
                         (P.id,) + STALE_PLAYTEST_LEFT_BY)
        st["tid"] = str(last[0]["task_id"]) if last else "-"
        st["left_by"] = ({"task": st["tid"], "event": last[0]["kind"],
                          "minutes_ago": int((now - float(last[0]["ts"] or now)) / 60)}
                         if last else {})
    tid = st["tid"]
    if not _allowed(c, P, tid):
        return []
    why = _stop_playtest(c, P)
    st["stops"] += 1
    return [_record(c, P, tid, "stale_playtest",
                    "stopped a playtest nobody owns" if not why
                    else "could not ask Studio to stop a playtest nobody owns",
                    {"in_play_minutes": kept, "stop_request": st["stops"],
                     "last_studio_run": st.get("left_by") or {}, "error": why,
                     "why": "Studio is in Play with no gate runner, studio.lock, session "
                            "Studio call, lease, queued run or reservation"})]


# ------------------------------------------------------------------ after an outage

def live_sessions(c, P) -> list[dict]:
    """Every session the store records as running for the project, with what Kilo says
    about it now: [{task, session, role, kilo}] (kilo: busy / idle / retry / stalled /
    missing / error / unreachable)."""
    q = ",".join("?" * len(LIVE_SESSION_STATUSES))
    rows = c.store.q(f"SELECT session_id, task_id, role, prompt_ts FROM sessions WHERE "
                     f"project_id=? AND ended_ts IS NULL AND role IN ('implementer','lead') AND "
                     f"status IN ({q})", (P.id, *LIVE_SESSION_STATUSES))
    out = []
    for r in rows:
        t = c.store.task(P.id, r["task_id"])
        if t is None or t["state"] in S.TERMINAL:
            continue
        try:
            directory = c.tracks.project_for(P, t).profile.workspace
            st = P.client.state(r["session_id"], directory=directory,
                                since_ts=float(r.get("prompt_ts") or 0))
            kilo = "stalled" if getattr(st, "stalled", False) else str(st.status)
        except Exception:                                        # noqa: BLE001
            kilo = "unreachable"
        out.append({"task": r["task_id"], "session": r["session_id"], "role": r["role"],
                    "kilo": kilo})
    return out


def after_router_back(c) -> Optional[dict]:
    """The router answered again after an outage (control._router_seen set `_router_back`).
    Every project is swept at once, and again once the dead-session grace has passed (a
    dead session is ended on its second sighting), so anything the outage killed is
    restarted within a few minutes instead of at the sweep's ordinary pace. Then one
    report: how long the router was away, each live session and what Kilo says about it,
    and what was restarted. Returns the report when it was written."""
    rb = c.__dict__.get("_router_back")
    if not isinstance(rb, dict):
        return None
    now = c.clock()
    grace = max((float(_setting(P, "self_heal_dead_session_minutes") or 0) * 60
                 for P in c.projects.values()), default=120.0)
    due = float(rb["ts"]) if int(rb.get("stage") or 0) == 0 else float(rb["ts"]) + grace + 15
    if now < due:
        return None
    for P in list(c.projects.values()):
        for act in sweep(c, P, force=True):
            if act.get("rule") in ("dead_session", "pending_abort"):
                rb.setdefault("restarted", []).append(
                    {"task": act.get("task"), "action": str(act.get("action"))[:160]})
    rb["stage"] = int(rb.get("stage") or 0) + 1
    if rb["stage"] < 2:
        return None
    c.__dict__.pop("_router_back", None)
    sessions = []
    for P in c.projects.values():
        try:
            sessions += live_sessions(c, P)
        except Exception as e:                                   # noqa: BLE001
            _log(c, f"{P.id}: live session check failed: {type(e).__name__}: {e}")
    going = [s for s in sessions if s["kilo"] in ("busy", "idle")]
    odd = [s for s in sessions if s["kilo"] not in ("busy", "idle")]
    restarted = rb.get("restarted") or []
    text = (f"The router was unreachable for {int(rb.get('down_s') or 0)} s and answers again. "
            f"{len(sessions)} live session(s) checked: {len(going)} going on"
            + (f" ({', '.join(s['task'] for s in going[:8])})" if going else "")
            + (f"; restarted: {', '.join(str(r['task']) for r in restarted[:8])}" if restarted
               else "; none had to be restarted")
            + (f"; still not right: " + ", ".join(f"{s['task']} ({s['kilo']})" for s in odd[:8])
               + " (the session rules take them from here)" if odd else "") + ".")
    home = sorted(c.projects)[0] if c.projects else ""
    report = {"text": text[:900], "kind": "router_back", "digest": True,
              "down_s": int(rb.get("down_s") or 0), "sessions": sessions[:40],
              "restarted": restarted[:20]}
    c.store.event(home, "", "operator_notice", detail=report)
    return report


# ------------------------------------------------------------------ 5 holds

def owner_alive(c, owner: str) -> Optional[bool]:
    """True / False for the owner kinds the sweep can check, None otherwise."""
    kind, _, ref = str(owner or "").partition(":")
    if not ref:
        return None
    try:
        if kind in _OWNER_CHECKS:
            got = _OWNER_CHECKS[kind](c, ref)
            return None if got is None else bool(got)
        if kind == "pid":
            from .autoheal import pid_alive
            return pid_alive(ref)
        if kind == "session":
            s = c.store.session(ref)
            return bool(s) and not s.get("ended_ts")
        if kind == "task":
            pid, _, tid = ref.partition("/")
            t = c.store.task(pid, tid)
            return bool(t) and t["state"] not in S.TERMINAL
        if kind in ("case", "lead_case"):
            from .lead import OPEN_STATES
            L = c._lead_any()
            case = L.case(ref) if L is not None else None
            return bool(case) and case["state"] in OPEN_STATES
    except Exception:                                            # noqa: BLE001
        return None
    return None


def _paused_ts(c, P, tid: str) -> float:
    r = c.store.q("SELECT MAX(ts) AS ts FROM transitions WHERE project_id=? AND task_id=? AND "
                  "to_state=?", (P.id, tid, S.PAUSED))
    return float((r[0]["ts"] if r else 0) or 0)


HOLD_KEPT = {"off": "retry_after_upgrade is off, so it waits until you resume it",
             "paused": "the project is paused, so it goes on when the project does"}


def _same_hold(c, P, tid: str, hold: dict) -> bool:
    """The task is still PAUSED under this very hold (a pass reads every task once, and a
    resume before this one can take seconds)."""
    cur = c.store.task(P.id, tid) or {}
    h = (cur.get("data") or {}).get("hold")
    return cur.get("state") == S.PAUSED and isinstance(h, dict) and \
        (h.get("owner"), h.get("set_ts")) == (hold.get("owner"), hold.get("set_ts"))


def _hold_not_kept(c, P, tid: str, hold: dict) -> dict:
    """The reason a hold was kept for is gone: the mark goes, whatever happens next."""
    if "kept" not in hold:
        return hold
    plain = {k: v for k, v in hold.items() if k != "kept"}
    if _same_hold(c, P, tid, hold):
        c.store.merge_data(P.id, tid, hold=plain)
    return plain


def _hold_kept(c, P, t: dict, hold: dict, why: str) -> list[dict]:
    """A crash guard's hold that another release would end, kept (v0.181.391). The sprint
    says why (next_action, and `kept` in the hold for the board). With the switch off
    nothing ends it by itself, so the owner is told, once per hold."""
    if why not in HOLD_KEPT or hold.get("kept") == why:
        return []
    tid = t["task_id"]
    if not _same_hold(c, P, tid, hold):
        return []                    # resumed or held anew since this pass read it
    release = str(hold.get("owner") or "").partition(":")[2] or "an older release"
    text = (f"The crash guard held {tid} under {release}. Another release runs now, but "
            + HOLD_KEPT[why] + ".")
    c.store.merge_data(P.id, tid, hold={**hold, "kept": why})
    c.store.update_task(P.id, tid, next_action=text[:500])
    if why != "off":
        return []
    c.store.event(P.id, tid, "operator_notice", detail={
        "text": text, "kind": "hold_kept", "alert_class": "watch", "task_id": tid,
        "title": f"{tid} stays held: retry_after_upgrade is off"})
    return [_record(c, P, tid, "hold", "operator notice: hold_kept",
                    {"hold": {**hold, "kept": why}, "alert_class": "watch"})]


def holds(c, P) -> list[dict]:
    out = []
    now = c.clock()
    hours = float(_setting(P, "self_heal_unowned_pause_hours") or 0)
    for t in c.store.tasks(P.id):
        if t["state"] != S.PAUSED:
            continue
        tid = t["task_id"]
        d = t.get("data") or {}
        hold = d.get("hold")
        if isinstance(hold, dict) and hold.get("owner"):
            exp = hold.get("expires_ts")
            expired = bool(exp) and now >= float(exp)
            alive = owner_alive(c, hold["owner"])
            if not expired and alive is not False:
                _hold_not_kept(c, P, tid, hold)      # (its release runs again)
                continue
            if not expired and str(hold["owner"]).startswith("crash_guard:"):
                # v0.181.391: its owner is the release that hung, so a new release ends the
                # hold: only with retry_after_upgrade on and the project not paused
                from .lead import upgrade_held_back
                back = upgrade_held_back(c, P)
                if back:
                    out += _hold_kept(c, P, t, hold, back)
                    continue
            hold = _hold_not_kept(c, P, tid, hold)
            if not _allowed(c, P, tid):
                continue
            why = (f"the hold expired ({hold.get('reason') or 'no reason'})" if expired else
                   f"the hold's owner {hold['owner']} is gone")
            try:
                c.resume(P.id, tid, actor="self_heal", note=f"self-heal: {why}")
            except Exception as e:                               # noqa: BLE001
                _log(c, f"{P.id}/{tid}: self-heal resume failed: {type(e).__name__}: {e}")
                continue
            out.append(_record(c, P, tid, "hold", "resumed the held task",
                               {"hold": hold, "expired": expired, "owner_alive": alive}))
            continue
        if not hours or t.get("pause_until"):
            continue                 # a budget / route pause resumes itself
        since = _paused_ts(c, P, tid)
        if not since or time.time() - since < hours * 3600:
            continue
        if float(d.get("pause_forgotten_noticed") or 0) == since:
            continue                 # once per pause
        if not _allowed(c, P, tid):
            continue
        hrs = int((time.time() - since) // 3600)
        text = (f"{tid} has been PAUSED for {hrs} h with no hold owner or expiry "
                f"({t.get('pause_reason') or 'no reason'}). Resume it, or pause it again "
                f"with --owner/--minutes.")
        c.store.event(P.id, tid, "operator_notice", detail={
            "text": text, "kind": "pause_forgotten", "alert_class": "pause_forgotten",
            "task_id": tid, "paused_hours": hrs})
        c.store.merge_data(P.id, tid, pause_forgotten_noticed=since)
        out.append(_record(c, P, tid, "hold", "operator notice: pause_forgotten",
                           {"paused_hours": hrs, "reason": str(t.get("pause_reason") or "")[:300],
                            "alert_class": "pause_forgotten"}))
    return out
