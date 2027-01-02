"""Sprints side by side in a project that is not a game ([software], project_kind.py).

The same tracks as a game's: a worktree and a branch for each, seats, the merge in its stages. What
is different for such a project stands here, and every place that asks does so behind `on(P)`; for a
game `on` is False and each of them takes the way it always took.

- **How many.** `[software] sprints_at_once` (1 as delivered) counts the main sprint and the tracks
  together, and only lowers what the PC allows. At 1 no new track can be made; what runs is finished.
- **Who serves a sprint** decides its seat: the first model the router names for its persona. A local
  one takes `gpu`, a Claude one `claude`. The project counts its own seats against its own number and
  takes any name that is free, so it does not wait behind a project that sits on the low ones.
- **The merge** is tested before main moves, on the adapter's copy of the commit, so a red gate leaves
  main and its folder alone. The landing is on record before git starts; one that stopped half way is
  put back by `put_back`: only files that are the track's to the letter, nothing else.
- **Afterwards** the work is pushed by the main sprint's rule, and the folder goes by folders.py with
  every check that makes, never with --force."""
from __future__ import annotations

import os
import re
import threading
import time

from foundry_automation import project_kind

from .. import states as S
from . import landing
from .landing import (LAND_AGAIN_S, NoAnswer, _changes, _lock, _lock_advice, _on_a_track, _still, _tops, put_back, standing)

SEATS = ("gpu", "claude")
KEEP_S = 300.0                       # how long the router's answer about a persona is used
ASK_AGAIN_S = 60.0                   # after a call that gave none
WAIT_ALERT_S = 1800                  # a sprint waits this long for a seat: the owner is told, once
PUSH_LOOK_S = 60                     # a push waits for a main sprint's review
FOLDER_TRIES_S = (0, 60, 300, 900, 3600)
_PC: dict = {"projects": list}       # the projects of this PC (TrackManager)

BRIEF = """
## This sprint runs beside others
It has a folder of its own, `{workspace}`, on branch `track/{track}`; other sprints of the project run
elsewhere at the same time. Work only in this folder and never change a file outside it, also not in
the project's main folder. What is here is what was committed on {main}: the unfinished work of other
sprints is not in it, and installed packages (.venv, node_modules) are not either. Make your own here
if you need them; do not link to another folder's. Commit on this branch. Never merge, rebase, push or
switch branches: when the sprint is done, the coordinator tests it together with {main} and merges it.
"""


def on(P) -> bool:
    return project_kind.is_software(P)


def number(P) -> int:
    """Sprints of this project that may run at once."""
    try:
        n = int(project_kind.settings(P)["sprints_at_once"])
    except (TypeError, ValueError):
        n = 1
    lo, hi = project_kind.BOUNDS["sprints_at_once"]
    return max(lo, min(hi, n))


def brief(c, P) -> str:
    return BRIEF.format(workspace=P.profile.workspace, track=c.tracks.track_name(P),
                        main=c.tracks.main_of(P).profile.branch)


def view(P) -> dict:
    """What the Tracks page needs to know ({} for a game)."""
    return {"plain": True, "sprints_at_once": number(P)} if on(P) else {}


# ------------------------------------------------------------------------- making a track

def refuse(tm, P, sprints, slot: str = "") -> None:
    """Raises TrackError when this project cannot have a new track now."""
    from .manager import TrackError
    if slot:
        raise TrackError("a project that is not a game runs its tracks on this PC, without a slot")
    if number(P) < 2:
        raise TrackError("this project runs one sprint at a time: raise Settings, Project that is not a "
                         "game, sprints_at_once to run others beside it")
    if project_kind.settings(P)["fresh_copy"] is not True:
        raise TrackError("the checks of this project run in the working folder ([software] fresh_copy is "
                         "off). A track is tested on a copy of its commit: switch fresh_copy on first")
    base = tm.base_sha(P)
    for s in sprints:
        try:
            spec = P.adapter.describe_at(s, base, P.ws)
            held = spec.data.get("spec_source") == "revision"
        except Exception:                                         # noqa: BLE001
            held = False
        if not held:
            raise TrackError(f"sprint {s} is not committed on {P.profile.branch} yet (its entry in the task "
                             "file, or its text): a track's folder holds only what is committed")


# --------------------------------------------------------------------------------- seats

def full(c, P, t=None) -> str:
    """Why this project starts no further sprint now ("" = it may)."""
    if not on(P):
        return ""
    n, tm = number(P), c.tracks
    mine = sorted({l["task_id"] for l in c.store.locks()
                   if l["resource"].startswith("writer:") and l["project_id"] == P.id})
    if len(mine) >= n:
        return (f"this project runs {n} sprint{'s' if n > 1 else ''} at once, [software] sprints_at_once: "
                f"{', '.join(mine)}")
    if tm.is_track(P) and len(mine) == n - 1:
        # the last place goes to the main folder's sprint, when one really waits for it
        for r in c.store.q("SELECT task_id, state FROM tasks WHERE project_id=? AND next_action LIKE "
                           "'waiting for a writer slot%'", (P.id,)):
            if r["state"] in (S.READY, S.CHANGES_REQUIRED, S.IMPLEMENTING, S.CLOSING) and \
                    r["task_id"] not in mine and not _on_a_track(c, P, r["task_id"]):
                return f"main sprint {r['task_id']} goes first"
    return ""


def _routes(P, persona: str):
    """The models the router has for a persona, first one first. None = it has not said yet. The last
    answer is used while it gives none."""
    ask = getattr(P.foundry, "persona_info", None)
    if not callable(ask):
        return None
    try:
        kept = P.foundry.__dict__.setdefault("_first_routes", {})
    except AttributeError:
        kept = {}
    now, got = time.monotonic(), kept.get(persona)
    if got and now < got["until"]:
        return got["routes"]
    routes, keep = (got or {}).get("routes"), ASK_AGAIN_S
    try:
        info = ask(persona)
        if isinstance(info, dict) and isinstance(info.get("routes"), list):
            routes, keep = [r for r in info["routes"] if isinstance(r, dict)], KEEP_S
    except Exception:                                             # noqa: BLE001 (403, 500: no answer)
        pass
    kept[persona] = {"until": now + keep, "routes": routes}
    return routes


def serves(P, task_id: str) -> str:
    """Who does this sprint's work: "local", "claude" or "other" ("" = the router has not said)."""
    from .resources import claude_settings
    try:
        routes = _routes(P, P.profile.persona("implementer", task_id))
    except Exception:                                             # noqa: BLE001
        return ""
    if routes is None:
        return ""
    first = routes[0] if routes else {}
    if first.get("source") == "local":
        return "local"
    claude = {claude_settings(Q.profile)["backend"] for Q in [P, *_PC["projects"]()]}
    return "claude" if first.get("backend") in claude else "other"


def _numbers(P, res: str) -> tuple:
    """(seats this project may hold, seats the PC has). (0, 0) = nobody counts them."""
    from .resources import claude_capacity, claude_settings, local_streams
    others = [Q for Q in _PC["projects"]() if Q.id != P.id]
    if res == "gpu":
        own = local_streams(P.profile)
        return own, max([own, *(local_streams(Q.profile) for Q in others)])
    caps = [claude_capacity(Q) for Q in others if claude_settings(Q.profile)["agents"] > 0]
    own = claude_capacity(P) if claude_settings(P.profile)["agents"] > 0 else min(caps, default=0)
    return own, max([own, *caps])


def pick_unit(store, P, task_id: str, res: str) -> str:
    """The seat this task takes: the one it holds, else any free one while this project and the PC have
    room. Without room one that is held, so the task waits for it and its note names who has it."""
    from .resources import base, unit_names
    rows = [l for l in store.locks() if base(l["resource"]) == res]
    for l in rows:
        if task_id and l["project_id"] == P.id and l["task_id"] == task_id:
            return l["resource"]
    own, pc = _numbers(P, res)
    taken = {l["resource"] for l in rows}
    mine = [l["resource"] for l in rows if l["project_id"] == P.id]
    if own and len(mine) >= own:
        return mine[0]
    if own and len(rows) >= pc:
        return rows[0]["resource"]
    return next(n for n in unit_names(res, (pc if own else 0) + len(rows) + 1) if n not in taken)


def no_answer(c, P, t: dict):
    """A track's session starts only when it is known which seat it needs. What it waits for, or None."""
    if not c.tracks.is_track(P) or serves(P, t["task_id"]) or any(
            r.startswith("writer:") for r in c.store.holds(P.id, t["task_id"])):
        return None
    c._note(P, t, "waiting for the router: it has not said which model does this sprint's work, so its "
                  "seat is not known")
    held = {"resource": "router", "project_id": P.id, "task_id": t["task_id"]}
    waits(c, P, t, held)
    return held


def waits(c, P, t: dict, held) -> None:
    """Since when a sprint of such a project waits for a seat; told once when that is long. None: it has
    its seat."""
    if not on(P):
        return
    pid, tid = P.id, t["task_id"]
    was = ((c.store.task(pid, tid) or t).get("data") or {}).get("seat_wait")
    if held is None:
        if was:
            c.store.merge_data(pid, tid, seat_wait=None)
            (t.get("data") or {}).pop("seat_wait", None)     # the step that goes on with `t` writes it back
            c.store.set_meta(f"owner_notice:{pid}:{tid}:seat", "")
        return
    what = str(held.get("resource") or "").split("#", 1)[0]
    if what not in (*SEATS, "router"):
        return
    now = c.clock()
    if not was or was.get("what") != what:
        c.store.merge_data(pid, tid, seat_wait={"what": what, "since": now})
        return
    if now - float(was["since"]) < WAIT_ALERT_S:
        return
    seat = {"gpu": "the local model", "claude": "a Claude seat",
            "router": "the router's answer which model does its work"}[what]
    who = "" if what == "router" else f" held by {held.get('project_id')}/{held.get('task_id')}"
    how = ("Look at its persona on Personas, and whether the coordinator's key may read it" if what == "router" else
           "More seats: [resources] " + ("local_streams" if what == "gpu" else "claude_agents") +
           ", when the PC and the subscription have room for them")
    c._owner_notice(P, tid, "seat", what, f"{pid}/{tid} waits for {seat}",
                    f"{tid} has waited {int((now - float(was['since'])) / 60)} minutes for {seat}{who}. It goes "
                    f"on by itself. {how}.")


# ------------------------------------------------------------------------------- landing

def settle_landing(mm, P, row: dict) -> bool:
    """A landing on record is finished or taken back. False = main's folder is not right yet."""
    rec = (row.get("data") or {}).get("landing")
    if not rec:
        return True
    ws, name = P.profile.workspace, row["name"]
    try:
        if not _still(mm, P, row, rec):
            busy = _lock(ws)
            blocked(mm, P, row, f"the landing stopped half way and git may still be at work in {ws}"
                                f"{f' (its lock file {busy})' if busy else ''}",
                    _lock_advice(ws, busy) or "It is looked at again in a moment")
            return False
        left = put_back(P, rec)
    except NoAnswer as e:
        left = str(e)
    if left:
        blocked(mm, P, row, f"a part of the track's work may stand in {ws} and cannot be taken back yet: {left}",
                _lock_advice(ws, left) or "Close the program that uses it")
        return False
    odd = rec.get("odd") or []
    mm._set(P, row, landing=None)
    mm.store.event(P.id, "", "track_landing_settled", detail={
        "track": name, "tip": rec["tip"][:12], **({"not_known": odd[:20]} if odd else {})})
    if odd:
        what = ", ".join(odd[:4]) + (f" and {len(odd) - 4} more" if len(odd) > 4 else "")
        mm.c._owner_notice(P, f"track:{name}", "landing_left", f"{rec['tip'][:12]} {what}",
                           f"{P.id}: look at {len(odd)} file{'s' if len(odd) > 1 else ''} in the main folder",
                           f"The landing of track {name} stopped half way and was taken back. These files in {ws} are "
                           f"neither as on {P.profile.branch} nor as on the track, so they were not touched: {what}. "
                           "If you did not change them, `git checkout -- <file>` brings them back. The merge goes on "
                           "by itself after that.")
    return True


_TAKEN = re.compile(r"(?:untracked|ignored) working tree files? would be (?:overwritten|removed)|"
                    r"would lose untracked files", re.I)
_HELD = re.compile(r"(?:unable to|cannot|could not|failed to) (?:unlink|create|write|rename|remove|open|delete)", re.I)


def _names(err: str) -> str:
    """The files git names: indented lines, or the ones in quotes."""
    got = re.findall(r"^\t(.+?)\s*$", err, re.M) or re.findall(
        r"(?:unlink|create|write|rename|remove|open|delete)[^'\n]*'([^'\n]+)'", err, re.I)
    return ", ".join(dict.fromkeys(got[:4]))


def land(mm, P, row: dict, cand: dict) -> bool:
    """main and its folder go from cand["base"] to cand["tip"]. False = not yet; the folder is as it was."""
    ws, base, tip = P.profile.workspace, cand["base"], cand["tip"]
    data = row.get("data") or {}
    if mm.clock() < float(data.get("land_again") or 0) or not settle_landing(mm, P, row):
        return False
    try:
        brings = [p for p, was, _ in _changes(ws, base, tip) if not was]
    except NoAnswer as e:
        blocked(mm, P, row, str(e), "Look at the repository with `git fsck`")
        return False
    mm._set(P, row, landing={
        "base": base, "tip": tip, "ts": mm.clock(), "dirs": _tops(ws, brings),
        "there": [p for p in brings if os.path.lexists(os.path.join(ws, *p.split("/")))]})
    r = landing._run(ws, "-c", "merge.autoStash=false", "merge", "--ff-only", "--no-overwrite-ignore", tip)
    row = mm.store.track(P.id, row["name"]) or row
    if P.ws.head() == tip:
        mm._set(P, row, landing=None, land_again=None)
        return True
    mm._set(P, row, landing={**row["data"]["landing"], "ended": True})
    settled = settle_landing(mm, P, mm.store.track(P.id, row["name"]) or row)
    mm._set(P, row, land_again=mm.clock() + LAND_AGAIN_S)
    if not settled:
        return False
    err = (r.stderr or r.stdout).strip()
    names = _names(err)
    if _TAKEN.search(err):
        blocked(mm, P, row, f"the track brings {names or 'a file'}, and a file of that name that git does not hold "
                            f"is in {ws}", "Move or rename yours; it was not touched",
                standing(P, base, tip, err))
    elif _lock_advice(ws, err):
        blocked(mm, P, row, f"git's lock file stands in the way of changes in {ws}", _lock_advice(ws, err))
    elif _HELD.search(err):
        blocked(mm, P, row, f"git could not change {names or 'a file'} in {ws}: a program has it open, or the "
                            "folder does not allow it", "Close that program. Your files are as they were")
    else:
        mm._ff_blocked(P, mm.store.track(P.id, row["name"]) or row, err)
    return False


def blocked(mm, P, row: dict, why: str, what: str, names=()) -> None:
    """`names`: the files that stand in its way. Once none of them is there any more the merge has its turn at the
    next gap between main sprints (v0.181.434, landing.moved)."""
    from .merge import FF_BLOCKED_ALERT_S
    name = row["name"]
    row = mm.store.track(P.id, name) or row
    since = (row.get("data") or {}).get("ff_blocked") or mm.clock()
    if (list(names) or None) != (row.get("data") or {}).get("ff_names"):
        mm._set(P, row, ff_names=list(names) or None)
    if not (row.get("data") or {}).get("ff_blocked"):
        mm._set(P, row, ff_blocked=since)
        row = mm.store.track(P.id, name) or row
    mm._wait(P, row, why)
    if mm.clock() - float(since) >= FF_BLOCKED_ALERT_S:
        mm.c._owner_notice(P, f"track:{name}", "ff_blocked", why, f"{P.id}: track {name} cannot merge",
                           f"{why}. {what}. The track is tested and done; its work is on branch "
                           f"{row.get('branch')}, and it merges by itself after that.")


def undo_rebase(wt: str) -> None:
    """A rebase or merge of ours that a stop left half way in the track's folder is taken back."""
    for name, how in (("rebase-merge", "rebase"), ("rebase-apply", "rebase"), ("MERGE_HEAD", "merge")):
        p = landing._run(wt, "rev-parse", "--git-path", name).stdout.strip()
        if p and os.path.exists(p if os.path.isabs(p) else os.path.join(wt, p)):
            landing._run(wt, how, "--abort")


def failed(c, P, row: dict, why: str) -> None:
    """A track that stops is told, once: no session starts for it by itself."""
    if why.startswith("merge declined"):
        return
    c._owner_notice(P, f"track:{row['name']}", "track_failed", f"{c.clock():.0f} {why}"[:200],
                    f"{P.id}: track {row['name']} stopped",
                    f"Track {row['name']} ({', '.join(row.get('sprints') or [])}) stopped: {why[:500]}. Its work is on "
                    f"branch {row.get('branch')} and in {row.get('worktree')}. Other sprints go on.")


# ------------------------------------------------------------------------------ afterwards

def after(P, head: str) -> dict:
    """What a merged track still has to do, for its record ({} for a game)."""
    return {"after": {"push": head, "folder": True}, "landing": None} if on(P) else {}


def _keep(c, P, name: str, **kv) -> dict:
    row = c.store.track(P.id, name)
    a = {k: v for k, v in {**((row["data"] or {}).get("after") or {}), **kv}.items() if v is not None}
    c.store.merge_track_data(P.id, name, after=a or None)
    return c.store.track(P.id, name)


def tick(c, P) -> None:
    """`P` is the main project. Landings that stopped half way first, then what merged tracks still owe."""
    if not on(P):
        return
    for row in c.store.tracks(P.id):
        d = row.get("data") or {}
        try:
            if d.get("landing"):
                settle_landing(c.tracks.merger, P, row)
            if row["state"] == "merged" and d.get("after"):
                finish(c, P, row)
        except Exception as e:                                    # noqa: BLE001 (this one again next time)
            c.log(f"track {row['name']}: {type(e).__name__}: {e}")


def finish(c, P, row: dict) -> None:
    a = (row.get("data") or {}).get("after") or {}
    if a.get("push") and c.clock() >= float(a.get("push_at") or 0):
        row = _push(c, P, row, a)
        a = (row.get("data") or {}).get("after") or {}
    if a.get("folder"):
        _folder(c, P, row, a)


def _unfinished(c, P) -> str:
    """The sprint of the main folder that has begun and is not at its end: what it committed is on main, and
    goes out with its own push, after its review."""
    for t in c.store.tasks(P.id):
        if t["state"] not in (S.COMPLETE, S.CANCELLED, S.FAILED, S.BLOCKED) and not c.store.task_track(
                P.id, t["task_id"]) and (t["attempt"] or t["started_ts"] or t["base_sha"]
                                         or (t["data"] or {}).get("queue_ts")):
            return t["task_id"]
    return ""


def _push(c, P, row: dict, a: dict) -> dict:
    """The merged commit goes to the project's remote by the rule of a main sprint's (engine._publish)."""
    from .. import infra
    from ..automation import get as auto_get
    name, sha, n = row["name"], a["push"], int(a.get("push_n") or 0)
    done = dict(push=None, push_n=None, push_at=None, push_why=None)
    pub = P.profile.publish or {}
    remote, branch = pub.get("remote") or P.profile.remote, pub.get("branch") or P.profile.branch
    if (pub.get("mode") or "none") == "none" or landing._run(
            P.profile.workspace, "remote", "get-url", str(remote or "")).returncode != 0:
        return _keep(c, P, name, **done)
    t = c.store.task(P.id, row["sprints"][-1])
    results: list = []
    try:
        cur = P.ws.remote_head(remote, branch)
        there = bool(cur) and P.ws.is_ancestor(sha, cur)        # a main sprint's push took it along
        first = "" if there else _unfinished(c, P)
        if first:                                 # no failed try
            return _keep(c, P, name, push_at=c.clock() + PUSH_LOOK_S, push_why=f"main sprint {first} is not "
                                                                               "approved yet")
        said = "there" if there else c._publish(P, t, sha, results, push=True, attempt=n, exact=True)
    except Exception as e:                                        # noqa: BLE001
        said, results = "", [e]
    if said:
        c.store.event(P.id, "", "track_pushed", detail={"track": name, "head": sha[:12], "to": f"{remote}/{branch}"})
        c.store.set_meta(f"owner_notice:{P.id}:track:{name}:push", "")
        return _keep(c, P, name, **done)
    why = "; ".join(str(getattr(r, "detail", r)) for r in results)[:300] or "git did not say why"
    wait = min(infra.MAX_BACKOFF, max(1, int(auto_get(P, "infra_backoff_seconds") or 0)) * (2 ** min(n, 20)))
    most = int(auto_get(P, "infra_retry_max") or 0)
    if most and n + 1 >= most:
        c._owner_notice(P, f"track:{name}", "push", sha, f"{P.id}: track {name} is not pushed yet",
                        f"Track {name} is merged into {branch} here, but the push to {remote} failed {n + 1} times: "
                        f"{why}. It is tried again by itself, every {infra.MAX_BACKOFF // 60} minutes at most.")
    return _keep(c, P, name, push_n=n + 1, push_at=c.clock() + wait, push_why=why)


def _folder(c, P, row: dict, a: dict) -> None:
    """One try at a time in a thread of its own, a few of them: the agents' server lets go of a folder
    only after a while."""
    from . import folders
    name, now = row["name"], c.clock()
    jobs = c.__dict__.setdefault("_plain_folders", {})
    box, n = jobs.get((P.id, name)), int(a.get("folder_n") or 0)
    if box is None:
        if now < float(a.get("folder_at") or 0) or folders.removing(c, P.id) == name:
            return
        job = folders.job_for(c, P, lambda _name: True, {"name": name, "how": "checkout"})
        box = jobs[(P.id, name)] = {}
        threading.Thread(target=folders.run, args=(job, box), daemon=True, name=f"trackfolder-{name}").start()
        return
    if not box.get("done"):
        return
    jobs.pop((P.id, name))
    how, why = box.get("ended") or ("stays", box.get("error") or "the look at it did not end")
    if how == "stays" and not os.path.lexists(row["worktree"]):
        how = "gone"
    over = dict(folder=None, folder_n=None, folder_at=None, folder_why=None)
    if how == "gone":
        _keep(c, P, name, **over)
        c.store.merge_track_data(P.id, name, worktree_removed=True)
        c.store.event(P.id, "", "track_worktree_removed", detail={"track": name, "why": "merged", "ok": True})
    elif how == "stays" and n + 1 < len(FOLDER_TRIES_S):
        _keep(c, P, name, folder_n=n + 1, folder_at=now + FOLDER_TRIES_S[n + 1], folder_why=why[:300])
    else:
        _keep(c, P, name, **over)
        c.store.merge_track_data(P.id, name, folder_stays=why[:300])
        c.store.event(P.id, "", "track_folder_not_removed", detail={
            "folder": name, "why": why, "digest": True,
            "text": f"track {name} is merged; its folder {row['worktree']} stays: {why}"[:600]})


__all__ = ["BRIEF", "SEATS", "after", "brief", "failed", "full", "land", "no_answer", "number", "on", "pick_unit",
           "refuse", "serves", "settle_landing", "tick", "undo_rebase", "view", "waits"]
