"""Tracks that have nothing left to do end by themselves: one whose merge was red and whose sprints were then put right
on main (v0.181.423), and a planned one whose sprints were done elsewhere (v0.181.424, `planned` below).

When the Studio batch of a merge is red after the merge landed, the Lead reopens the red sprints on main (or on a
repair lane) and the track fails (merge._repair_red). Nothing came back to the track after that repair: it stayed
`failed`, and its folder with it. Once a minute this looks at the failed tracks. One that fits becomes `merged`,
with the note `data.settled`:

  - its merge landed, only its Studio batch was red, and every red sprint was reopened for a repair or is owed to
    another sprint that verifies it;
  - all of its sprints, and those others, are COMPLETE and their work is on main;
  - main holds the end of its branch (its merged commit when the branch is gone);
  - nothing tests it, merges it or removes its folder.

A track that failed for any other reason stays as it is. Nothing is removed here: the folder goes the way of
folders.py, with every check that makes, and the branch and all commits stay. At most ROUND tracks a round, so that
the first look after an update does not ask git, and have sprints graded again, for all old ones at once; one
line for the owner's digest says which they were.

A planned track that never started, whose sprints are all COMPLETE and on main, becomes `merged` too (`data.settled.elsewhere`),
and its slot is free again. When its branch or its folder holds something main does not, it is not ended: `data.leftover`
says what, the digest names it once a week, and the upkeep and the clean-up of its slot no longer wait for it
(slotkeep.bound) unless an agent lane is there. It keeps its assignment: no other track is given that slot meanwhile."""
from __future__ import annotations

import json
import os

from .. import states as S

EVERY_S = 60
ROUND = 3
AGAIN_S = 3600                     # a track git did not agree to
YOUNG_S = 3600                     # a planned track is left alone this long after it was made
NAME_S = 7 * 86400                 # how often the digest names one that waits for somebody
FETCHED_S = 600                    # how old the last look at a lane on a slot may be
RED = "merge Studio batch red"


def _repair(c, P, row: dict) -> dict:
    """{reopened, owed} of the red batch the track failed with; {} when that is not known."""
    d = row.get("data") or {}
    if isinstance(d.get("red_repair"), dict):
        return d["red_repair"]
    since = float((d.get("studio_batch") or {}).get("finished") or 0)            # one from before this version
    for e in c.store.q("SELECT detail FROM events WHERE project_id=? AND kind='track_studio_repair' AND ts>=? "
                       "ORDER BY ts DESC LIMIT 200", (P.id, since - 1)) if since else []:
        try:
            got = json.loads(e["detail"] or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(got, dict) and got.get("track") == row["name"]:
            return {"reopened": got.get("reopened") or [], "owed": got.get("owed") or {}}
    return {}


def waits(c, P, row: dict, git: bool = True) -> str:
    """"" when the records say that this failed track is finished, else what it waits for. `git`: ask it too
    whether the sprints' work is on main; without it only the records are read."""
    from .manager import LIVE_STATES
    d = row.get("data") or {}
    why = str((d.get("failed") or {}).get("why") or "")
    other = (f"its merge failed ({why[:80] or 'no reason was kept'}). Retry the merge, or press \"Already on main\" on the "
             "track when its work is there")
    batch = d.get("studio_batch") or {}
    red = {str(r.get("sprint") or "") for r in batch.get("results") or [] if r.get("result") not in ("PASS", "SKIPPED")}
    if not why.startswith(RED) or not red or d.get("candidate") or not d.get("merge_head"):
        return other
    got = _repair(c, P, row)
    owed = dict(got.get("owed") or {})
    if not got or red - set(got.get("reopened") or []) - set(owed):
        return other
    def not_yet(sid: str) -> str:
        return f"its merge's Studio batch was red; it goes by itself when {sid} is complete and on {P.profile.branch}"
    sids, tasks = [*row["sprints"], *sorted(set(map(str, owed.values())))], {}
    for sid in sids:
        t = tasks[sid] = c.store.task(P.id, sid) or {}
        if t.get("state") == S.CANCELLED:
            return other
        lane = c.store.track(P.id, c.store.task_track(P.id, sid)) or {}
        if t.get("state") != S.COMPLETE or lane.get("state") in LIVE_STATES:
            return not_yet(sid)
    for sid in set(map(str, owed.values())):                      # it has to have run after the red one
        done = c.store.q("SELECT MAX(ts) AS ts FROM transitions WHERE project_id=? AND task_id=? AND to_state=?",
                         (P.id, sid, S.COMPLETE))[0]["ts"]
        if float(done or 0) <= float(batch.get("finished") or 0):
            return other
    for sid in sids if git else ():
        if not c.tracks.delivered(P, tasks[sid]):
            return not_yet(sid)
    return ""


def _held(c, P, row: dict) -> bool:
    """Whether main holds the end of its branch."""
    from .manager import _git
    r = _git(P.profile.workspace, "rev-parse", "--verify", "--quiet", f"refs/heads/{row['branch']}^{{commit}}", check=False)
    end = r.stdout.strip() if r.returncode == 0 else row["data"]["merge_head"]
    return bool(P.ws.is_ancestor(end, c.tracks.base_sha(P)))


def _elsewhere(c, P, row: dict, now: float) -> bool:
    """Whether the records say that all sprints of this planned track were done elsewhere and are on main."""
    if now - float(row.get("created_ts") or now) < YOUNG_S or not row["sprints"]:
        return False
    for sid in row["sprints"]:
        t = c.store.task(P.id, sid) or {}
        if t.get("state") != S.COMPLETE or c.store.task_track(P.id, sid) == row["name"] or not c.tracks.delivered(P, t):
            return False
    return True


def _left(c, P, row: dict):
    """What a planned track holds that main does not ("" = nothing), or None when that cannot be said now."""
    from .manager import _git
    ws, name = P.profile.workspace, row["name"]
    if (row.get("data") or {}).get("host"):                   # an agent lane: only as its slot was just seen
        key = (P.id, name)
        if not (c.tracks._fetch_out.get(key) or {}).get("ok") or c.clock() - c.tracks._fetched.get(key, -1e18) > FETCHED_S:
            return None
    r = _git(ws, "rev-parse", "--verify", "--quiet", f"refs/heads/{row['branch']}^{{commit}}", check=False)
    end = r.stdout.strip()
    if end:
        r = _git(ws, "rev-list", "--count", f"{c.tracks.base_sha(P)}..{end}", check=False)
        if r.returncode != 0:
            return None
        n = int(r.stdout.strip() or 0)
        if n:
            return f"{n} commit{'s' if n > 1 else ''} on its branch {'are' if n > 1 else 'is'} not on {P.profile.branch}"
    files, wt = [], row.get("worktree") or ""
    if (row.get("data") or {}).get("remote_worktree"):        # the real folder is on the slot
        from .. import lane_fetch as LF
        try:
            files = [x[1] for x in LF.dirty_rows(c.tracks._workspace(P, row))]
        except Exception:                                     # noqa: BLE001 - its slot does not say
            return None
    elif os.path.exists(os.path.join(wt, ".git")):
        r, own = _git(wt, "status", "--porcelain", check=False), _git(wt, "rev-list", "--count", f"{c.tracks.base_sha(P)}..HEAD", check=False)
        if r.returncode != 0 or own.returncode != 0:
            return None
        n = int(own.stdout.strip() or 0)
        if n:                                                 # not on its branch, or on none
            return f"{n} commit{'s' if n > 1 else ''} in its folder {'are' if n > 1 else 'is'} not on {P.profile.branch}"
        files = [x[3:].strip('"') for x in r.stdout.splitlines()]
    if files:
        from .folders import OURS                             # the settings files Foundry writes there
        n = len([x for x in files if not OURS.fullmatch(x)])
        if n:
            return f"{n} file{'s' if n > 1 else ''} in its folder {'are' if n > 1 else 'is'} not committed"
    return ""


def _planned(c, P, row: dict, now: float) -> bool:
    """Ends the planned track whose records fit, or names what keeps it. True when it ended."""
    name, old = row["name"], (row.get("data") or {}).get("leftover")
    left = _left(c, P, row)
    if left is None:
        return False
    end = ""
    if not left:
        from .manager import _git
        end = _git(P.profile.workspace, "rev-parse", "--verify", "--quiet", f"refs/heads/{row['branch']}^{{commit}}",
                   check=False).stdout.strip()
    with c.store.tx():
        new = c.store.track(P.id, name) or {}                 # started, stopped or given another sprint meanwhile
        if new.get("state") != "planned" or new.get("sprints") != row["sprints"]:
            return False
        if left:
            said = float((old or {}).get("said") or 0)
            say = now - said >= NAME_S
            c.store.merge_track_data(P.id, name, leftover={"ts": float((old or {}).get("ts") or now), "what": left,
                                                           "said": now if say else said})
            if say:
                c.store.event(P.id, "", "self_heal", detail={
                    "action": "track needs a look", "track": name, "outcome": "waiting",
                    "reason": f"track {name}: its sprints are done, but {left}. Stop the track, or bring its work to "
                              f"{P.profile.branch}"[:240]})
            return False
        note = {"ts": now, "by": "coordinator", "sprints": list(row["sprints"]), "elsewhere": True}
        c.store.merge_track_data(P.id, name, settled=note, leftover=None, merge_stage="merged", merge_wait=None)
        c.store.update_track(P.id, name, state="merged", merged_sha=end, current_sprint="")
        c.store.event(P.id, "", "track_settled", detail={"track": name, **note})
        c.store.set_meta(_key(P.id), json.dumps([*_told(c, P), name]))
    c.tracks.resources.release_studio(P, name, "track finished")
    c.tracks.resources.release_for_track(P, name)
    return True


def _look_soon(c, P, now: float) -> None:
    looks = (c.__dict__.get("_track_folders") or {}).get(P.id)
    if looks:
        from .folders import AGAIN_S as SOON
        looks["next"] = min(looks["next"], now + SOON)             # not only tomorrow


def _key(pid: str) -> str:
    return f"tracks_settled:{pid}"


def tick(c, P) -> list:
    """The tracks that ended in this round. `P` is the main project."""
    now = c.clock()
    st = c.__dict__.setdefault("_settle", {}).setdefault(P.id, {"next": 0.0, "no": {}})
    if now < st["next"]:
        return []
    st["next"] = now + EVERY_S
    from .folders import removing
    out, asked = [], 0
    for row in c.store.tracks(P.id):
        d = row.get("data") or {}
        if row["state"] == "planned":
            try:
                if not _elsewhere(c, P, row, now):
                    if d.get("leftover"):
                        c.store.merge_track_data(P.id, row["name"], leftover=None)
                    continue
                if asked >= ROUND or st["no"].get(row["name"], 0) > now:
                    continue
                asked += 1
                if _planned(c, P, row, now):
                    _look_soon(c, P, now)
                    out.append(row["name"])
                    continue
            except Exception as e:                                # noqa: BLE001 - this one another time, the others now
                c.log(f"track {row['name']}: {type(e).__name__}: {e}")
            st["no"][row["name"]] = now + AGAIN_S
            continue
        if row["state"] != "failed" or d.get("delivered") or st["no"].get(row["name"], 0) > now or \
                removing(c, P.id) == row["name"]:
            continue
        try:
            if waits(c, P, row, git=False):
                continue
            if asked >= ROUND:
                break
            asked += 1                                            # git is asked for these alone
            held = not waits(c, P, row) and _held(c, P, row)
        except Exception as e:                                    # noqa: BLE001 - this one another time, the others now
            c.log(f"track {row['name']}: {type(e).__name__}: {e}")
            held = False
        if not held:
            st["no"][row["name"]] = now + AGAIN_S
            continue
        got = _repair(c, P, row)
        note = {"ts": now, "by": "coordinator", "sprints": sorted(map(str, got.get("reopened") or [])),
                "owed": got.get("owed") or {}}
        with c.store.tx():
            new = c.store.track(P.id, row["name"]) or {}          # a merge or a stop asked for meanwhile comes first
            if new.get("state") != "failed" or (new.get("data") or {}).get("failed") != d.get("failed"):
                continue
            c.store.merge_track_data(P.id, row["name"], settled=note, merge_stage="merged", merge_wait=None)
            c.store.update_track(P.id, row["name"], state="merged", merged_sha=d["merge_head"], current_sprint="")
            c.store.event(P.id, "", "track_settled", detail={"track": row["name"], **note})
            c.store.set_meta(_key(P.id), json.dumps([*_told(c, P), row["name"]]))
        _look_soon(c, P, now)
        out.append(row["name"])
    if not asked and _told(c, P):
        names = _told(c, P)
        n = len(names)
        with c.store.tx():                         # said once, also when it stops right here
            c.store.event(P.id, "", "self_heal", detail={            # the kind the daily digest prints
                "action": "tracks finished", "tracks": names, "outcome": "done",
                "reason": f"{n} track{'s' if n > 1 else ''} ended, all sprints done and on {P.profile.branch}; the folders can go: "
                          f"{', '.join(names[:8])}{' and more' if n > 8 else ''}"[:240]})
            c.store.set_meta(_key(P.id), "[]")
    return out


def _told(c, P) -> list:
    try:
        got = json.loads(c.store.meta(_key(P.id)) or "[]")
    except ValueError:
        return []
    return [str(x) for x in got] if isinstance(got, list) else []
