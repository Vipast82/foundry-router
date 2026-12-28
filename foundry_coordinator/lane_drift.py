"""Lane drift: a trial merge per running lane (NATIVE_OPERATOR_HELPERS 5).

A lane meets the project branch only at its merge (tracks/merge.py _rebase). On 2026-11-27/28
lanes ran for days, drifted hundreds of commits behind master and met real conflicts only
then; the operator queued `next_session` notes ("merge master into this lane now") by hand
(store.add_operator_message). With [automation] lane_drift_check on, every
lane_drift_every_minutes each running lane is trial-merged with the project branch here on
the workstation:

  tip       the track branch of a local lane, the fetched mirror refs/lanes/<host>/<name> of
            a lane on a slot (lane_fetch keeps it fresh): the slot is never contacted;
  behind    `git rev-list --count <tip>..<branch>`; under lane_drift_min_behind: nothing;
  trial     `git merge-tree --write-tree --name-only --no-messages <branch> <tip>` in the main
            workspace: objects only, no ref, index or worktree changes (git >= 2.38);
  real      conflicted paths the merge does not resolve by itself: not docs/memory/**, the
            union files, the counted specs (merge.union_safe) or a count pin's file.

Real conflicts on a set of files not reported for this lane yet queue ONE next-session note to
the lane's current sprint (action id internal:drift:<lane>:<hash of the files>), unless a
drift note for the lane is still undelivered or the sprint is APPROVED / CLOSING (its merge is
near). Every check is an event (`lane_drift`) and the track's data `drift` for the board.
The git work runs in a background thread; its results are written on the next sweep.
"""

from __future__ import annotations

import hashlib
import subprocess
import threading
from typing import Optional

from . import states as S
from .automation import get as auto_get

EVERY_S = 60.0
GIT_TIMEOUT_S = 180
QUIET_STATES = (S.APPROVED, S.CLOSING)


def _on(P) -> bool:
    try:
        return bool(auto_get(P, "lane_drift_check"))
    except Exception:                                            # noqa: BLE001
        return False


def _num(P, key: str, default: float) -> float:
    try:
        return max(0.0, float(auto_get(P, key)))
    except Exception:                                            # noqa: BLE001
        return default


def _git(ws: str, *args) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", ws, *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=GIT_TIMEOUT_S)


def tip_ref(row: dict) -> str:
    d = row.get("data") or {}
    if d.get("host"):
        return f"refs/lanes/{d['host']}/{row['name']}"
    return f"refs/heads/{row['branch']}"


def check(ws: str, branch: str, tip: str, min_behind: int, resolved) -> dict:
    """The trial merge of one lane (pure git; no store). `resolved(path)` = the merge
    resolves a conflict in that path by itself."""
    out = {"tip": tip, "behind": 0, "files": [], "real": [], "error": ""}
    try:
        if _git(ws, "rev-parse", "--verify", "-q", tip).returncode != 0:
            out["error"] = f"{tip} does not exist here"
            return out
        r = _git(ws, "rev-list", "--count", f"{tip}..refs/heads/{branch}")
        out["behind"] = int((r.stdout or "0").strip() or 0)
        if out["behind"] < min_behind:
            out["skipped"] = True
            return out
        r = _git(ws, "merge-tree", "--write-tree", "--name-only", "--no-messages",
                 f"refs/heads/{branch}", tip)
        if r.returncode == 0:
            return out
        if r.returncode != 1:
            out["error"] = (r.stderr or r.stdout or "merge-tree failed").strip()[-300:]
            return out
        lines = [l.strip() for l in (r.stdout or "").splitlines()]
        files = []
        for l in lines[1:]:
            if not l:
                break
            if l not in files:
                files.append(l)
        out["files"] = files
        out["real"] = [f for f in files if not resolved(f)]
    except Exception as e:                                       # noqa: BLE001
        out["error"] = f"{type(e).__name__}: {e}"[:300]
    return out


def _resolver(c, P):
    from .tracks import pins as PN
    from .tracks.merge import union_safe
    try:
        pin_files = {p.file for p in PN.for_project(P, c.tracks.setting(P, "count_pins"))}
    except Exception:                                            # noqa: BLE001
        pin_files = set()
    return lambda f: union_safe(f) or f.replace("\\", "/") in pin_files


def _due(c, P, st: dict) -> list:
    now = c.clock()
    every = _num(P, "lane_drift_every_minutes", 60) * 60
    out = []
    for r in c.store.tracks(P.id):
        if r["state"] != "running" or not r.get("current_sprint"):
            continue
        if now - st["at"].get(r["name"], -1e18) < every:
            continue
        out.append(r)
    return out


def sweep(c, P, sync: bool = False) -> list:
    """Once a minute: write the finished checks, start the due ones. Never raises."""
    try:
        if not _on(P) or c.tracks.is_track(P):
            return []
        all_st = c.__dict__.setdefault("_lane_drift", {})
        st = all_st.setdefault(P.id, {"at": {}, "job": None, "results": [], "swept": -1e18})
        now = c.clock()
        if not sync and now - st["swept"] < EVERY_S:
            return []
        st["swept"] = now
        job = st.get("job")
        if job is not None and job.is_alive():
            return []
        done, st["results"] = list(st["results"]), []
        st["job"] = None
        applied = [x for x in (_apply(c, P, row, res) for row, res in done) if x]
        rows = _due(c, P, st)
        if rows:
            for r in rows:
                st["at"][r["name"]] = now
            ws, branch = P.profile.workspace, P.profile.branch
            mb = int(_num(P, "lane_drift_min_behind", 25))
            res_fn = _resolver(c, P)
            work = [(r, tip_ref(r)) for r in rows]

            def run():
                for r, tip in work:
                    st["results"].append((r, check(ws, branch, tip, mb, res_fn)))
            if sync:
                run()
                applied += sweep_results(c, P, st)
            else:
                t = threading.Thread(target=run, name=f"lane-drift-{P.id}", daemon=True)
                st["job"] = t
                t.start()
        return applied
    except Exception as e:                                       # noqa: BLE001
        try:
            c.log(f"{P.id}: lane drift check failed: {type(e).__name__}: {e}")
        except Exception:                                        # noqa: BLE001
            pass
        return []


def sweep_results(c, P, st: dict) -> list:
    done, st["results"] = list(st["results"]), []
    return [x for x in (_apply(c, P, row, res) for row, res in done) if x]


def _apply(c, P, row: dict, res: dict) -> Optional[dict]:
    pid, name = P.id, row["name"]
    cur = c.store.track(pid, name)
    if not cur or cur["state"] != "running":
        return None
    sprint = cur.get("current_sprint") or ""
    real = sorted(res.get("real") or [])
    queued = ""
    why = ""
    if real and sprint:
        t = c.store.task(pid, sprint) or {}
        key = hashlib.sha1("\n".join(real).encode()).hexdigest()[:10]
        aid = f"internal:drift:{name}:{key}"
        pending = c.store.q("SELECT action_id FROM operator_messages WHERE action_id LIKE ? AND "
                            "status='queued'", (f"internal:drift:{name}:%",))
        if t.get("state") in QUIET_STATES or t.get("state") in S.TERMINAL:
            why = f"{sprint} is {t.get('state')}: its merge handles it"
        elif c.store.operator_message(aid):
            why = "this set of files was reported already"
        elif pending:
            why = "a drift note for this lane is not delivered yet"
        else:
            text = (f"The project branch ({P.profile.branch}) is {res.get('behind')} commits "
                    f"ahead of this lane and a trial merge conflicts in {', '.join(real[:12])}"
                    + (f" and {len(real) - 12} more" if len(real) > 12 else "")
                    + f". Before your next step: `git merge {P.profile.branch}` in this lane, "
                      f"resolve those files keeping both sides' intent, run the sprint's checks "
                      f"and commit the merge. Do not rebase (the merge integrates a lane with "
                      f"merge commits by merge).")
            c.store.add_operator_message(aid, pid, sprint, "", "task", "next_session",
                                         "coordinator", text)
            queued = aid
    info = {"ts": c.clock(), "behind": res.get("behind"), "files": (res.get("files") or [])[:40],
            "real": real[:40], "queued": queued, "error": res.get("error") or "",
            "skipped": bool(res.get("skipped"))}
    c.store.merge_track_data(pid, name, drift=info)
    c.store.event(pid, sprint, "lane_drift", detail={
        "track": name, "tip": res.get("tip"), **info, **({"why_not": why} if why else {}),
        **({"digest": True} if queued else {})})
    return {"track": name, **info}
