"""A track whose merge was red, and whose sprints were then put right on main, ends by itself (v0.181.423).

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
line for the owner's digest says which they were."""
from __future__ import annotations

import json

from .. import states as S

EVERY_S = 60
ROUND = 3
AGAIN_S = 3600                     # a track git did not agree to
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
        looks = (c.__dict__.get("_track_folders") or {}).get(P.id)
        if looks:
            from .folders import AGAIN_S as SOON
            looks["next"] = min(looks["next"], now + SOON)         # not only tomorrow
        out.append(row["name"])
    if not asked and _told(c, P):
        names = _told(c, P)
        n = len(names)
        with c.store.tx():                         # said once, also when it stops right here
            c.store.event(P.id, "", "self_heal", detail={            # the kind the daily digest prints
                "action": "tracks finished", "tracks": names, "outcome": "done",
                "reason": f"{n} track{'s' if n > 1 else ''} repaired on {P.profile.branch} after a red merge; the folders can go: "
                          f"{', '.join(names[:8])}{' and more' if n > 8 else ''}"[:240]})
            c.store.set_meta(_key(P.id), "[]")
    return out


def _told(c, P) -> list:
    try:
        got = json.loads(c.store.meta(_key(P.id)) or "[]")
    except ValueError:
        return []
    return [str(x) for x in got] if isinstance(got, list) else []
