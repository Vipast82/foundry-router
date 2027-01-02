"""Test a track's merged code before main moves ([automation] merge_test_first).

Without it a merge moves main first and checks afterwards: 42 of the 101 merge Studio batches of
2026 were red on main, and every sprint after them worked on top. With it, once the track is
rebased onto main:

- the main CHECKOUT (the only place Rojo and Studio read) takes the branch `merge-check/<track>`
  at the track's tip while a check of the merge runs. The branch main stays where it is.
- green: main moves to what was tested, in one step, only from the commit it was tested on.
- red: main never had it. The red sprints are opened again on the track, a few rounds at most.
- a check that waits (Studio in use, a retry, the owner) gives the checkout back to main, so main
  sprints go on. When main moved meanwhile, the track is rebased and tested again; a Studio batch
  goes on where it was when only documents changed.

Commits made on the candidate meanwhile (the coordinator's own documents, a person's) are never
lost: they land with it, or go to main and to the track when it leaves.

`data.candidate` of a merging track: {branch, base: main's commit, tested: the commit the checks
judge, tip: the same with what was committed on it since, was: what the track's record said
before, hold_until?: Studio loads the merged project file}."""

from __future__ import annotations

import json
import os

from foundry_automation.project_words import say as project_say

from . import landing, plain
from .manager import _git

PREFIX = "merge-check/"
SETTING = "merge_test_first"
ROUNDS = 3                               # red -> repaired on the track -> tested again
AGAIN_ALERT = 4                          # main moved so many times during one merge: the owner is told
KEPT = "merge-kept/"                     # a candidate with commits that are nowhere else
WAS = ("ff_spans", "merge_base", "merge_head", "merged_files", "merged_total", "merged_commits")


def on(mm, P) -> bool:
    if plain.on(P):                      # not a game: always, and nothing is checked out for it
        return True
    try:
        return bool(mm.tm.setting(P, SETTING))
    except (KeyError, TypeError):
        return False


def of(row) -> dict:
    return dict(((row or {}).get("data") or {}).get("candidate") or {})


def using(row) -> bool:
    """A check of this merge runs in the main checkout now (or Studio loads it for one)."""
    d = (row or {}).get("data") or {}
    if not row or row.get("state") != "merging":
        return False
    stage = d.get("merge_stage")
    return bool((d.get("merge_bg") and stage == "gate") or stage == "gate_running"
                or (stage == "studio_batch" and (d.get("studio_batch") or {}).get("leased"))
                or of(row).get("hold_until"))


def current(P) -> str:
    """The branch the main checkout is on ("" = none, or git gives no answer). Asked on every
    tick, so git's own HEAD file is read where that is one."""
    try:
        with open(os.path.join(P.profile.workspace, ".git", "HEAD"), encoding="utf-8") as f:
            head = f.read().strip()
        return head[len("ref: refs/heads/"):] if head.startswith("ref: refs/heads/") else ""
    except (OSError, ValueError):            # a worktree: .git is a file
        pass
    return _git(P.profile.workspace, "symbolic-ref", "-q", "--short", "HEAD",
                check=False).stdout.strip()


def testing(P) -> str:
    """The track whose merged code is in the main checkout, whatever the records say."""
    cur = current(P)
    return cur[len(PREFIX):] if cur.startswith(PREFIX) else ""


def _main(P) -> str:
    return _git(P.profile.workspace, "rev-parse", "--verify", "-q",
                f"refs/heads/{P.profile.branch}", check=False).stdout.strip()


def _same_code(P, a: str, b: str) -> bool:
    """The two commits differ in documents at most."""
    return bool(a and b) and _git(P.profile.workspace, "diff", "--quiet", a, b, "--", ".",
                                  ":(exclude)docs", check=False).returncode == 0


def start(mm, P, row: dict, pre: str, tip: str) -> dict:
    """What the ff step notes instead of moving main. {} = this merge goes the usual way."""
    if not on(mm, P) or not tip or tip == pre or not P.ws.is_ancestor(pre, tip):
        return {}
    data = row.get("data") or {}
    return {"branch": PREFIX + row["name"], "base": pre, "tip": tip, "tested": tip,
            "was": {k: data.get(k) for k in WAS}}


def go_on(mm, P, row: dict) -> dict:
    """The Studio batch of the last try, when main moved by documents only since: the runs that
    passed stay passed."""
    data = row.get("data") or {}
    old, cand = data.get("tested") or {}, of(row)
    if not old.get("studio_batch") or not _same_code(P, old.get("tip"), cand.get("tip")):
        return {}
    return {"merge_stage": "studio_batch", "gate": old.get("gate"),
            "studio_batch": {**old["studio_batch"], "leased": False, "current": None,
                             "head": cand["tip"]}}


def enter(mm, P, row: dict) -> bool:
    """The main checkout holds the candidate, so a check may start. False = it waits (said on
    the track). Always True for a merge without a candidate."""
    cand = of(row)
    if not cand:
        return True
    if plain.on(P):                      # the checks run on a copy of the commit
        ok = plain.project_kind.settings(P)["fresh_copy"] is True
        if not ok:
            mm._wait(P, row, "the checks of this project run in the working folder ([software] fresh_copy is "
                             "off): a track is tested on a copy only. Switch fresh_copy on")
        return ok
    ws, name = P.profile.workspace, row["name"]
    cur = current(P)
    if cur == cand["branch"]:
        hold = float(cand.get("hold_until") or 0)
        if hold > mm.clock():
            mm._wait(P, row, "Studio loads the merged project file")
            return False
        if hold:
            mm._set(P, row, candidate={k: v for k, v in cand.items() if k != "hold_until"})
        return True
    if cur != P.profile.branch:
        mm._wait(P, row, f"main checkout is on {cur or 'no branch'}, not {P.profile.branch}")
        return False
    quiet, why = mm.tm.main_quiescent(P)
    if quiet:                                # a session of a blocked or paused sprint may still write
        from ..prep_queue import open_session
        why = open_session(mm.c, P)
    if why:
        mm._wait(P, row, why)
        return False
    dirty = mm._main_dirty(P)
    if dirty:
        mm._wait_dirty(P, row, dirty)
        return False
    mm._not_dirty(P, row)
    if _main(P) != cand["base"]:
        again(mm, P, row)
        return False
    if mm.clock() < float((row.get("data") or {}).get("land_again") or 0):
        return False                         # a file that did not change a moment ago: the track says so
    r, mine = landing.keeping(P, cand["base"], cand["tip"], lambda *flag: _git(
        ws, "checkout", "-q", *flag, "-B", cand["branch"], cand["tip"], check=False))
    if r.returncode != 0:
        err = (r.stderr or r.stdout).strip()
        landing.in_the_way(mm, P, row, mine) if mine else mm._ff_blocked(
            P, row, err, landing.standing(P, cand["base"], cand["tip"], err))
        return False
    if not landing.whole(mm, P, row, cand["base"], cand["tip"], r.stderr):
        _git(ws, "branch", "-q", "-D", cand["branch"], check=False)
        return False
    if (row.get("data") or {}).get("ff_blocked"):
        mm._set(P, row, ff_blocked=None, ff_names=None)
    # what a leave without the track's record measures the later commits against
    mm.store.set_meta(f"candidate_on:{P.id}", json.dumps({"branch": cand["branch"],
                                                          "tip": cand["tip"]}))
    mm.store.event(P.id, "", "track_candidate_checkout", detail={
        "track": name, "tip": cand["tip"][:12], "main": cand["base"][:12]})
    if _reload(mm, P, row, cand["base"], cand["tip"]):
        from .merge import ROJO_RELOAD_WAIT_S
        mm._set(P, row, candidate={**cand, "hold_until": mm.clock() + ROJO_RELOAD_WAIT_S})
        mm._wait(P, mm.store.track(P.id, name) or row, "Studio loads the merged project file")
        return False
    return True


def _reload(mm, P, row: dict, a: str, b: str) -> bool:
    """Rojo reads its project file only when it starts: when a and b have different ones it is
    restarted."""
    from foundry_automation.studio_sync import mode_of
    if mode_of(P.profile) != "rojo" or _git(
            P.profile.workspace, "diff", "--quiet", a, b, "--",
            "default.project.json", check=False).returncode == 0:
        return False
    why = mm._reload_studio(P, row)
    mm.store.event(P.id, "", "track_candidate_reload", detail={"track": row["name"],
                                                               "problem": why})
    return True


def again(mm, P, row: dict) -> None:
    """Main moved while the candidate waited: rebase and test once more."""
    data, cand = row.get("data") or {}, of(row)
    batch = data.get("studio_batch") or {}
    n = int(data.get("candidate_again") or 0) + 1
    keep = {"tip": cand.get("tested"), "gate": data.get("gate"), "studio_batch": batch} \
        if data.get("merge_stage") == "studio_batch" and batch.get("results") else None
    mm.tm.resources.release_studio(P, row["name"], "main moved")
    mm._set(P, row, **(cand.get("was") or {}), candidate=None, tested=keep, studio_batch=None,
            merge_bg=None, gate=None, merge_stage="wait", candidate_again=n,
            # git could not move main and no file is known to stand there: only the next try says
            # whether that is over, so it has its turn (v0.181.433, engine._landing_drain)
            **({"ff_names": []} if data.get("ff_blocked") and not data.get("ff_names") else {}))
    if n == 1:                               # an earlier merge's notice is over: told anew
        mm.store.set_meta(f"owner_notice:{P.id}:track:{row['name']}:candidate_again", "")
    mm.store.event(P.id, "", "track_candidate_again", detail={
        "track": row["name"], "tested_on": str(cand.get("base") or "")[:12], "times": n})
    if n >= AGAIN_ALERT:
        mm.c._owner_notice(
            P, f"track:{row['name']}", "candidate_again", f"main moved {AGAIN_ALERT} times",
            f"{P.id}: track {row['name']} is tested again and again",
            f"Main moved {AGAIN_ALERT} times while the merge of track {row['name']} was being "
            f"tested, so its checks started again each time. It goes on by itself. To let it land "
            f"sooner, hold the next main sprints until it is merged.")


def land(mm, P, row: dict) -> bool:
    """Main moves to what was tested. False = not yet (it waits, or is tested again)."""
    cand = of(row)
    if not cand:
        return True
    ws, name, base = P.profile.workspace, row["name"], cand["base"]
    main, ref = _main(P), f"refs/heads/{P.profile.branch}"
    if current(P) == cand["branch"]:
        head = P.ws.head()
        if main != head and not _same_code(P, cand["tested"], head):
            again(mm, P, row)                    # code nobody checked was committed on it
            return False
        if main == base:
            # only from the commit it was tested on; the files are these already
            r = _git(ws, "update-ref", "-m", f"merge {row['branch']} (tested)", ref, head, base,
                     check=False)
            if r.returncode != 0:
                mm._wait(P, row, f"git cannot move {P.profile.branch}: "
                                 f"{' '.join((r.stderr or r.stdout).split())[:220]}")
                return False
        elif main != head:                       # a stop between the two steps below: it has it
            again(mm, P, row)
            return False
        _git(ws, "symbolic-ref", "HEAD", ref)
    elif not P.ws.is_ancestor(cand["tip"], main):
        # nothing had to run in the checkout (a carried gate, documents only), or it left
        cur = current(P)
        if cur != P.profile.branch:
            mm._wait(P, row, f"main checkout is on {cur or 'no branch'}, not {P.profile.branch}")
            return False
        if not _same_code(P, cand["tested"], cand["tip"]):
            again(mm, P, row)
            return False
        if main != base:
            again(mm, P, row)
            return False
        quiet, why = mm.tm.main_quiescent(P)
        dirty = mm._main_dirty(P) if quiet else []
        if not quiet or dirty:
            mm._wait_dirty(P, row, dirty) if dirty else mm._wait(P, row, why)
            return False
        if plain.on(P):
            if not plain.land(mm, P, row, cand):
                return False
        else:
            r = landing.land(mm, P, row, base, cand["tip"], cand["tip"], _git)
            if r is None:
                return False
            if r.returncode != 0:
                err = (r.stderr or r.stdout).strip()
                mm._ff_blocked(P, row, err, landing.standing(P, base, cand["tip"], err))
                return False
    head = _main(P)
    if not P.ws.is_ancestor(cand["tested"], head):
        mm._wait(P, row, f"{P.profile.branch} does not have the tested commit "
                         f"{cand['tested'][:12]} yet")
        return False
    mm._exempt_for_main(P, [sha for sha, _ in P.ws.commits(base, head)])
    mm._set(P, row, candidate=None, tested=None, merge_head=head, ff_blocked=None, ff_names=None,
            main_dirty=None, merge_wait=None, candidate_rounds=None, candidate_again=None,
            batch_faults=None)
    _git(ws, "branch", "-q", "-D", cand["branch"], check=False)
    mm.store.event(P.id, "", "track_fast_forwarded", detail={
        "track": name, "from": base[:12], "to": head[:12], "tested_first": True,
        "files": len((row.get("data") or {}).get("merged_files") or [])})
    return True


def drop(mm, P, row) -> None:
    """A new attempt starts from nothing: the checkout back, main's record as it was."""
    if of(row):
        mm._set(P, row, merge_stage=None, merge_bg=None, studio_batch=None)
        settle(mm, P)
        row = mm.store.track(P.id, row["name"])
        mm._set(P, row, **(of(row).get("was") or {}), candidate=None, tested=None)


def settle(mm, P) -> None:
    """The main checkout is on main whenever no check of a candidate runs. After every step of a
    merge and on every tick, also after a coordinator that stopped half way."""
    rows = [r for r in mm.store.tracks(P.id) if of(r)]
    cur = current(P)
    left = json.loads(mm.store.meta(f"candidate_leaving:{P.id}") or "{}")
    if left and cur and not cur.startswith(PREFIX):
        # stopped between the checkout and the commits made on the candidate: they are kept
        mm.store.set_meta(f"candidate_leaving:{P.id}", "")
        _tell_kept(mm, P, left["track"], left["kept"], left["commits"])
    if cur.startswith(PREFIX):
        if landing.on_record(mm.store, P):       # that is made good first (landing.tick)
            return
        row = mm.store.track(P.id, cur[len(PREFIX):])
        if row and of(row) and using(row):
            return
        if not _leave(mm, P, cur, row):
            return
    for r in rows:
        r = mm.store.track(P.id, r["name"]) or r
        if of(r) and r["state"] != "merging":        # red, or stopped: main never had it
            mm._set(P, r, **(of(r).get("was") or {}), candidate=None, tested=None)


def _leave(mm, P, branch: str, row) -> bool:
    ws, name = P.profile.workspace, branch[len(PREFIX):]
    head, cand = P.ws.head(), of(row)
    on_ = json.loads(mm.store.meta(f"candidate_on:{P.id}") or "{}")
    tip = cand.get("tip") or (on_.get("tip") if on_.get("branch") == branch else "") or (_git(ws, "rev-parse", "--verify", "-q", f"refs/heads/{row['branch']}",
                                   check=False).stdout.strip() if row else "")
    more = _git(ws, "rev-list", "--reverse", f"{tip}..{head}", f"^refs/heads/{P.profile.branch}",
                check=False).stdout.split() if tip else []
    kept, leaving = f"{KEPT}{name}-{head[:12]}", f"candidate_leaving:{P.id}"
    if more:                                 # first: a stop from here on loses none of them
        _git(ws, "branch", "-q", "-f", kept, head)
        mm.store.set_meta(leaving, json.dumps({"track": name, "kept": kept, "commits": more[:50]}))
    r = _git(ws, "checkout", "-q", P.profile.branch, check=False)
    note = f"owner_notice:{P.id}:track:{name}:candidate_stuck"
    if r.returncode != 0:
        if more:
            mm.store.set_meta(leaving, "")
            _git(ws, "branch", "-q", "-D", kept, check=False)
        why = f"git cannot put the main checkout back on {P.profile.branch}: " \
              f"{' '.join((r.stderr or r.stdout).split())[:220]}"
        mm.c._owner_notice(P, f"track:{name}", "candidate_stuck", why,
                           f"{P.id}: the main checkout is on {branch}",
                           f"{why}. No main sprint starts meanwhile. Commit or put back what git "
                           f"names in {ws}; the rest goes by itself.")
        return False
    if mm.store.meta(note):                  # the same trouble later is told again
        mm.store.set_meta(note, "")
    if row:
        landing.whole(mm, P, row, _main(P), head, r.stderr, back=True)
    lost = [] if not more else _bring(mm, P, row, head, more)
    if (tip and not lost) or (_git(ws, "merge-base", "--is-ancestor", head, P.profile.branch,
                                   check=False).returncode == 0):
        for b in (branch, kept) if more else (branch,):
            _git(ws, "branch", "-q", "-D", b, check=False)
    else:
        # under a name of its own: the next test of this track makes merge-check/<track> anew
        if _git(ws, "branch", "-q", "-M", branch, kept, check=False).returncode != 0:
            kept = branch
        _tell_kept(mm, P, name, kept, lost or [head])
    if more:
        mm.store.set_meta(leaving, "")
    _reload(mm, P, row or {"name": name}, head, P.profile.branch)
    return True


def _tell_kept(mm, P, name: str, kept: str, shas: list) -> None:
    what = ", ".join(s[:12] for s in shas)
    mm.store.event(P.id, "", "warning", detail={"track": name, "candidate_kept": (
        f"branch {kept} has commits that may not be on {P.profile.branch}: {what}"[:900])})
    mm.c._owner_notice(P, f"track:{name}", "candidate_kept", f"{kept}: {what}"[:900],
                       f"{P.id}: commits kept on branch {kept}",
                       f"Commits made while track {name} was tested may not be on "
                       f"{P.profile.branch}: {what[:600]}. They are kept on branch {kept}. Take "
                       f"over what is needed, then delete that branch.")


def _bring(mm, P, row, head: str, shas: list) -> list:
    """Commits made on top of the candidate: all to the track, and to main those that are not the
    evidence of the track's own sprints. Returns those that got to neither."""
    ws = P.profile.workspace
    wt = (row or {}).get("worktree") or ""
    theirs = bool(wt and os.path.isdir(wt)) and _git(wt, "merge", "--ff-only", head,
                                                     check=False).returncode == 0
    if theirs and of(row):
        mm._set(P, row, candidate={**of(row), "tip": head}, merge_head=head)
    own = tuple(p for s in (row or {}).get("sprints") or []
                for p in (f"docs/progress/{s}_", f"docs/evidence/{s}/"))
    took, lost = [], []
    for sha in shas:
        files = _git(ws, "diff-tree", "--no-commit-id", "--name-only", "-r", "-z", sha,
                     check=False).stdout.split("\0")
        files = [f for f in files if f]
        if own and files and all(f.startswith(own) for f in files):
            if not theirs:
                lost.append(sha)
            continue
        r = _git(ws, "cherry-pick", "--allow-empty", sha, check=False)
        if r.returncode != 0:
            _git(ws, "cherry-pick", "--abort", check=False)
            lost.append(sha)
            continue
        took.append(P.ws.head())
    mm._exempt_for_main(P, took)
    return lost


def reopen(mm, P, row: dict, red: list) -> list:
    """The red sprints again, on their own track: main does not have the code. [] = nothing to
    open (off, no such sprint, or tried ROUNDS times)."""
    from .. import states as S
    lead, name = getattr(mm.c, "lead", None), row["name"]
    n = int((row.get("data") or {}).get("candidate_rounds") or 0)
    if not mm.tm.setting(P, "merge_red_repair") or lead is None or not lead.enabled(P) or n >= ROUNDS:
        return []
    tip, out = of(row).get("tip") or "", []
    # first: a stop after the first sprint is open again must not find a track that merges
    mm.store.update_track(P.id, name, state="running")
    for r in red:
        sid = str(r.get("sprint") or "")
        t = mm.store.task(P.id, sid) if sid else None
        if t is None or t["state"] != S.COMPLETE or sid in out:
            continue
        rows = "; ".join(str(x) for x in (r.get("failures") or [])[:12]) or r.get("result")
        try:
            mm.c.repair_reopen(P.id, sid, [d for d in out if d in mm._plan_deps(P, sid)],
                               "lead_manager", f"track {name} merge check", (
                f"Lead repair (track {name} merge): {sid}'s code was tested together with the main "
                f"branch before the merge, and the check was {r.get('result')} at {tip[:12]}: "
                f"{rows}. The main branch does not have this code yet; your worktree has it with "
                f"main's newest work in it. " + project_say(P, "Read the gate's lines file and evidence log for the "
                "failing rows, find why each one fails, fix it within the sprint's file list, and "
                "report DONE when the sprint's checks are green; the merge is then tested again. "
                "Do not weaken an assertion or pin a red baseline to make a row pass.")),
                               track=name, base=tip)
        except Exception as e:                                    # noqa: BLE001
            mm.store.event(P.id, sid, "warning", detail={
                "merge_repair": f"{type(e).__name__}: {e}"[:300], "track": name})
            continue
        out.append(sid)
    if out:
        mm.tm.resources.release_studio(P, name, "merge check red")
        mm._set(P, row, candidate_rounds=n + 1, merge_stage=None, merge_bg=None, merge_wait=None,
                studio_batch=None, tested=None, gate_retries=0, gate_retry_at=None,
                batch_faults=None, candidate_again=None)
        mm.store.update_track(P.id, name, current_sprint=out[0])
        mm.store.event(P.id, "", "track_candidate_red", detail={
            "track": name, "reopened": out, "round": n + 1, "of": ROUNDS})
    else:
        mm.store.update_track(P.id, name, state="merging")       # nothing opened: it fails, as told
    return out
