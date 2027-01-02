"""Merging a finished track back into master (Team Lead piece 2, merge part).

Only at a quiescent point of the main sprint (no live main session, no main
task between a bound head and its close), never mid-session. Stages, each
recorded in the track's data (`merge_stage`) so a restart resumes:

  wait      -> the main sprint is quiescent
  rebase    integrate <master> in the worktree (nothing when master is already in
            the track, a merge when the track has merge commits, else `git
            rebase`); a conflict (beyond docs/memory/**) is aborted and becomes
            a Lead repair in the worktree (lead.open_track_repair: merge master,
            resolve, commit; done -> the merge retries by itself) plus a decision
            whose default waits for that repair ("retry the merge after the Lead
            repair"); with no Lead repair the default is "stop this track", and
            a timeout that stops it raises an alert naming the unmerged sprints
  ff        fast-forward master to the track branch in the main checkout; the
            track's commits are added to every open main task's coordinator
            commits (bookkeeping B1), so the main sprint's scope checks exempt them
  gate      the project's checks on the merge result in the main checkout, for
            the merged files: the studio_gate runner (fast lane gate module)
            under a Studio lease when the track needs Studio, else the adapter's
            verify; a green gate of the last sprint that still carries to the
            merged head (fast_lane._carries) is reused
  studio_batch  (2026-10-28, [automation] merge_studio_batch) after a green verify:
            the scripted Studio gate ([studio_calls], studio_calls.py) in the main
            checkout for each sprint of the track that [studio_calls] covers, in order,
            back to back under ONE Studio lease (it waits like the gate's lease above);
            the sprints with no suites of their own share ONE full regression at the end.
            The assets are built first, Studio-tested once at the end; a failing sprint
            fails the track naming it and its rows (and gets them as its findings); a
            tooling ERROR retries that sprint, never re-running the ones that passed
  done      record `track_merged`, remove the worktree (the branch is kept)

A red gate leaves the merged commits on master and the track `failed` with the
findings: the operator (or the chat) decides; nothing is reverted by itself.

With [automation] merge_test_first (candidate.py) the ff step moves nothing: the gate and the
Studio batch run on the merged code first, and master moves in _finish, when they are green.
"""

from __future__ import annotations

import hashlib
import os
import secrets
import time
from typing import Optional

from .. import states as S
from ..adapters.base import FAIL, PASS, UNKNOWN
from ..adapters.git import GitError
from ..adapters.project import failed_findings
from ..profile import matches_any
from . import candidate as CD
from . import landing as LD
from . import plain
from .manager import TrackError, _git


DECISION_DEFAULT = "stop this track"
ON_MAIN_ALREADY = "its work is already on main"      # the owner about a failed or stopped track
NOT_ON_MAIN = "its work is not on main"              # ... and takes that back

# coordinator project memory: notes are appended on both sides, so a conflict there is two
# new sections, never a real disagreement (2026-10-28 backend-1/S57a: CONVENTIONS.md stopped
# the merge and the decision timeout applied "stop this track")
MEMORY_PREFIX = "docs/memory/"
# 2026-11-03: the copy1 and rt2 merges conflicted only in docs/progress/STATE.md (each side
# added its own sprint row) and each cost a Lead repair session. These row/section logs keep
# both sides too; a table row both sides changed keeps the track's row (the track's sprint
# wrote it), never two copies.
UNION_FILES = ("docs/progress/STATE.md", "docs/progress/state/DECISIONS.md",
               "docs/progress/state/KNOWN_ISSUES.md")


# 2026-11-16: every AU lane adds rows to tests/RegressionIndex.lua and bumps the one entry
# count in its Lune spec, so every lane merge conflicted on that count line (ORI-2 three
# times, FIN-5a1, FIN-3a) and the decision default stopped the track. The spec's conflict is
# master's hunk plus the track's comment lines and ids, with the count set to the real
# number of entries in the merged index. The index file itself is never auto-resolved.
COUNTED_SPECS = {"tests/lune/specs/RegressionIndex.spec.luau":
                 ("tests/RegressionIndex.lua", r'^        id = "')}


def union_safe(path: str) -> bool:
    p = path.replace("\\", "/")
    return p.startswith(MEMORY_PREFIX) or p in UNION_FILES or p in COUNTED_SPECS


def counted_spec(text: str, entries: int) -> str:
    """A counted-index spec conflict resolved: theirs (master), the track's own `--`
    comment lines added before T.eq, its new ids added to the description, and the
    `#index.entries, N,` count set to `entries`. Raises ValueError when a hunk is not
    that shape (the caller then stops for a human)."""
    import re
    nl = "\r\n" if "\r\n" in text else "\n"
    cnt = re.compile(r"(#index\.entries,\s*\r?\n\s*)(\d+)(,)")

    def ids(t: str) -> list:
        m = re.search(r'"entry count \((.*)\)"', t)
        return [x.strip() for x in re.split(r"\s[+-]\s", " " + m.group(1))] if m else []

    def merge(m) -> str:
        ours, theirs = m.group(1), m.group(2)
        if not cnt.search(ours) or not cnt.search(theirs):
            raise ValueError("not an entry-count hunk")
        have = set(line.strip() for line in theirs.splitlines())
        notes = [line for line in ours.splitlines() if line.strip().startswith("--")
                 and line.strip() not in have]
        out = cnt.sub(lambda c: c.group(1) + str(entries) + c.group(3), theirs, count=1)
        theirs_ids = set(ids(theirs))
        new = [i for i in ids(ours) if i and i not in theirs_ids]
        if new:
            out, n = re.subn(r'\)"', " + " + " + ".join(new) + ')"', out, count=1)
            if n != 1:
                raise ValueError("no description to extend")
        if notes:
            k = out.find("T.eq(")
            k = out.rfind(nl, 0, k) + len(nl) if k > 0 else 0
            out = out[:k] + nl.join(notes) + nl + out[k:]
        return out
    return re.sub(r"<<<<<<< [^\r\n]*\r?\n(.*?)(?:\|\|\|\|\|\|\| [^\r\n]*\r?\n.*?)?=======\r?\n"
                  r"(.*?)>>>>>>> [^\r\n]*\r?\n", merge, text, flags=re.S)


def _resolve_counted_specs(wt: str, files: list) -> list:
    """Resolve the counted-index specs among `files` in place; the files left to resolve,
    or None when one can't be (its index conflicts too, or the hunk is not a count)."""
    import re
    norm = {f: f.replace("\\", "/") for f in files}
    specs = [f for f in files if norm[f] in COUNTED_SPECS]
    for f in specs:
        idx, rx = COUNTED_SPECS[norm[f]]
        if idx in norm.values():
            return None                              # the index itself conflicts: a human
        try:
            with open(os.path.join(wt, idx), encoding="utf-8", newline="") as fh:
                entries = len(re.findall(rx, fh.read(), flags=re.M))
            p = os.path.join(wt, f)
            with open(p, encoding="utf-8", newline="") as fh:
                text = counted_spec(fh.read(), entries)
        except (OSError, ValueError):
            return None
        with open(p, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
        _git(wt, "add", "--", f, check=False)
    return [f for f in files if f not in specs]


def union_rows(text: str, track_first: bool = False) -> str:
    """union_text, but a markdown table row (`| key | ...`) present on both sides of a hunk
    appears once: the track's version. In a rebase the track is the second side; when main is
    merged into the track it is the first (`track_first`, v0.181.372: main's older row won)."""
    import re
    nl = "\r\n" if "\r\n" in text else "\n"

    def key(line: str) -> str:
        m = re.match(r"^\|\s*([^|]+?)\s*\|", line)
        k = m.group(1) if m else ""
        return "" if set(k) <= set("-: ") else k

    def merge(m) -> str:
        ours = m.group(1).rstrip("\r\n").splitlines()
        theirs = m.group(2).rstrip("\r\n").splitlines()
        keep, other = (ours, theirs) if track_first else (theirs, ours)
        tkeys = {key(x) for x in keep if key(x)}
        other = [x for x in other if not (key(x) and key(x) in tkeys)]
        ours, theirs = (keep, other) if track_first else (other, keep)
        return nl.join(ours + theirs) + nl
    return re.sub(r"<<<<<<< [^\r\n]*\r?\n(.*?)(?:\|\|\|\|\|\|\| [^\r\n]*\r?\n.*?)?=======\r?\n"
                  r"(.*?)>>>>>>> [^\r\n]*\r?\n", merge, text, flags=re.S)


def union_text(text: str) -> str:
    """Every conflict hunk becomes ours, a blank line, then theirs (both kept)."""
    import re
    nl = "\r\n" if "\r\n" in text else "\n"
    return re.sub(r"<<<<<<< [^\r\n]*\r?\n(.*?)(?:\|\|\|\|\|\|\| [^\r\n]*\r?\n.*?)?=======\r?\n"
                  r"(.*?)>>>>>>> [^\r\n]*\r?\n",
                  lambda m: m.group(1).rstrip("\r\n") + nl + nl + m.group(2), text, flags=re.S)


def _unmerged(wt: str) -> list:
    """Files git reports as conflicted (U) in the worktree."""
    return [f for f in _git(wt, "diff", "--name-only", "-z", "--diff-filter=U",
                            check=False).stdout.split("\0") if f]


def _both_sides(wt: str, files: list) -> bool:
    """Every conflicted file is there on both sides: one that a side deleted and the other
    changed is a real disagreement, never "keep both" (v0.181.372)."""
    sides: dict = {}
    for line in _git(wt, "ls-files", "-u", "-z", check=False).stdout.split("\0"):
        meta, _, name = line.partition("\t")
        if name:
            sides.setdefault(name, set()).add(meta.split()[-1])
    return all({"2", "3"} <= sides.get(f, set()) for f in files)


def _integrated(wt: str, ref: str) -> bool:
    """True when `ref` is in HEAD and no rebase or merge is still in progress."""
    for name in ("rebase-merge", "rebase-apply", "MERGE_HEAD"):
        p = _git(wt, "rev-parse", "--git-path", name, check=False).stdout.strip()
        if p and os.path.exists(p if os.path.isabs(p) else os.path.join(wt, p)):
            return False
    return _git(wt, "merge-base", "--is-ancestor", ref, "HEAD",
                check=False).returncode == 0


def _resolve_memory_conflicts(wt: str, how: str, limit: int = 50, pins=None) -> bool:
    """Resolve rebase/merge conflicts that touch ONLY docs/memory/** by keeping both sides,
    continuing a rebase step by step. False (nothing changed beyond the attempt) when any
    other file conflicts: the caller aborts and opens the usual decision. `pins` = the
    project's count pins (pins.py): a conflict in a pin's file that is only about the count
    resolves too."""
    from . import pins as PN
    pin_files = {p.file for p in pins or []}
    for _ in range(limit):
        files = _unmerged(wt)
        if not files:
            return True
        if not all(union_safe(f) or f.replace("\\", "/") in pin_files for f in files) \
                or not _both_sides(wt, files):
            return False
        files = _resolve_counted_specs(wt, files)
        if files is None:
            return False
        for f in [f for f in files if f.replace("\\", "/") in pin_files]:
            p = os.path.join(wt, f)
            try:
                with open(p, encoding="utf-8", newline="") as fh:
                    text = PN.resolve(fh.read(), [x for x in pins
                                                  if x.file == f.replace("\\", "/")])
            except (OSError, ValueError):
                return False                         # more than a count: a person or the Lead
            with open(p, "w", encoding="utf-8", newline="") as fh:
                fh.write(text)
            _git(wt, "add", "--", f, check=False)
            files = [x for x in files if x != f]
        for f in files:
            p = os.path.join(wt, f)
            try:
                with open(p, encoding="utf-8", newline="") as fh:
                    text = fh.read()
            except (OSError, ValueError):
                return False                         # not text we can join: a person or the Lead
            with open(p, "w", encoding="utf-8", newline="") as fh:
                fh.write(union_text(text) if f.replace("\\", "/").startswith(MEMORY_PREFIX)
                         else union_rows(text, track_first=how != "rebase"))
            _git(wt, "add", "--", f, check=False)
        if how == "rebase":
            r = _git(wt, "-c", "core.editor=true", "rebase", "--continue", check=False)
            if r.returncode == 0:
                return True
        else:
            r = _git(wt, "commit", "--no-edit", check=False)
            return r.returncode == 0
    return False
# D (2026-10-28): a merge gate that ends in a tooling fault (a runner that exited without
# a verdict, an ERROR/UNKNOWN result, checks that could not run) is retried this many times
# with this backoff (doubling) before the track fails
GATE_TOOLING_RETRIES = 2
GATE_RETRY_BACKOFF_S = 60
FF_BLOCKED_ALERT_S = 600
OWNER_WAIT = "waiting for the owner: another place than the game's TEST place is open in Studio"


def _owner_wait(sig: str) -> str:
    from ..autoheal import OWNER_FIX
    return f"waiting for the owner: {OWNER_FIX[sig]}" if sig in OWNER_FIX else OWNER_WAIT


ROJO_RELOAD_WAIT_S = 120             # a Rojo restart + place reopen settles before the retry
# 2026-10-28 (backend-1 / S57a): while a Lead repair of the conflict runs (lead.py
# open_track_repair) the decision's default waits for it and retries the merge, so a timeout
# never drops finished work; "stop this track" is the default only when no Lead repair runs
DECISION_AFTER_REPAIR = "retry the merge after the Lead repair"
DECISION_OPTIONS = (DECISION_DEFAULT, "retry the merge", "keep the branch, no merge",
                    DECISION_AFTER_REPAIR)
TIMEOUT_ACTOR = "coordinator (decision timeout)"
# 2026-11-03: five tracks (name1, backend-1, birds, poi, rt2) were STOPPED by this timeout with
# every sprint COMPLETE, and a stopped track can never merge again: the finished work of 14
# sprints sat on branches for days while the sprints read COMPLETE. With finished work the
# timeout now retries the merge (each retry may open a fresh Lead repair), then keeps the branch
# as a FAILED track, which the operator can re-request; it never stops the track.
TIMEOUT_RETRIES = 2


WAIT_CLOCK_KEYS = ("merge_window_since", "merge_hold_since")


def wait_clock(data: dict, stage, now: float) -> dict:
    """NATIVE_OPERATOR_HELPERS 1: the fields that go with a change of merge stage. Entering
    stage `wait` from anything else stamps `merge_window_since` once; staying in `wait` (only its
    reason changing) keeps the stamp; leaving `wait` clears it and the merge window's hold.
    Its own field, beside `merge_wait_since`: that one is the landing drain's, starts with the
    first wait reason and goes on through the gate. Before v0.181.372 the drain timed the wait
    from the row's `updated_ts`, which every `_wait` reason change ("main sprint busy: FIN-6 IMPLEMENTING" -> "... VERIFYING") reset,
    so a lane waiting for hours never looked 30 minutes old (vis2a, tour1a: 2026-11-27/28)."""
    if stage == "wait":
        if (data or {}).get("merge_stage") in (None, "", "wait") and \
                (data or {}).get("merge_window_since"):
            return {}
        return {"merge_window_since": now, "merge_hold_since": None}
    return {k: None for k in WAIT_CLOCK_KEYS}


def _repair_running(data: dict) -> Optional[dict]:
    """The conflict's Lead repair while it runs, else None."""
    lr = ((data or {}).get("conflict") or {}).get("lead_repair")
    if isinstance(lr, dict) and lr.get("status") == "running" and lr.get("case_id"):
        return lr
    return None


_STUDIO_OWNED_SUFFIXES = (".GATE", ".BOOT", ".EVIDENCE")


def _studio_owned(check: str) -> bool:
    """Checks only a Studio run in the main checkout can satisfy (the project's gate
    verdict, boot lines, evidence log, gate bound to the head)."""
    c = str(check or "")
    return c.endswith(_STUDIO_OWNED_SUFFIXES) or "gate_bound" in c


class MergeManager:
    def __init__(self, tm):
        self.tm = tm
        self.c = tm.c
        self.store = tm.store
        self.clock = tm.clock
        # (project, track) -> covered sprints the last batch plan found no Studio run for
        self._studio_free: dict = {}

    # ------------------------------------------------------------------ requests

    def mark_delivered(self, P, name: str, actor: str, on: bool = True) -> dict:
        """The owner says a failed or stopped track's finished work is on main already (squashed
        or picked by hand, so git does not see it): the sprints that wait for it go on. `on` =
        False takes a mark back."""
        P = self.tm.main_of(P)
        row = self.store.track(P.id, name)
        if row is None:
            raise TrackError(f"no track {name}")
        if row["state"] not in ("failed", "stopped"):
            raise TrackError(f"track {name} is {row['state']}: only a failed or stopped track "
                             "can be marked as already on main")
        self._set(P, row, delivered={"by": actor, "ts": self.clock(), "head": P.ws.head()}
                  if on else None)
        self.store.event(P.id, "", "track_marked_delivered", detail={"track": name, "on": on,
                                                                     "actor": actor})
        return self.store.track(P.id, name)

    def request(self, P, name: str, actor: str) -> dict:
        """The operator asks for the merge (track_merge): allowed when every sprint
        of the track is COMPLETE, or to retry after a conflict / failed gate."""
        P = self.tm.main_of(P)
        row = self.store.track(P.id, name)
        if row is None:
            raise TrackError(f"no track {name}")
        if row["state"] == "merged":
            raise TrackError(f"track {name} is already merged")
        open_ = [s for s in row["sprints"]
                 if (self.store.task(P.id, s) or {}).get("state") != S.COMPLETE]
        if row["state"] == "stopped" and open_:
            raise TrackError(f"track {name} is already stopped with unfinished sprints "
                             f"({', '.join(open_[:4])})")
        # a stopped track whose sprints all finished is recoverable: its work is on the branch
        if open_ and row["state"] != "failed":
            raise TrackError(f"track {name}: not finished ({', '.join(open_[:4])})")
        if open_:
            raise TrackError(f"track {name} failed with unfinished sprints "
                             f"({', '.join(open_[:4])}); stop it or re-queue them")
        going = self._attempt_running(P, row)
        if going:
            raise TrackError(f"track {name}: {going} now and goes on by itself; ask again when it "
                             "ended, or stop the track to end it")
        from .folders import removing                  # v0.181.414
        if removing(self.c, P.id) == name:
            raise TrackError(f"track {name}: its work is on {P.profile.branch} and its folder is being removed now; "
                             "there is nothing to merge")
        if not (row.get("data") or {}).get("host") and not os.path.isdir(row["worktree"] or ""):
            raise TrackError(f"track {name}: its folder {row['worktree']} is gone, so there is nothing to merge from; "
                             f"its branch {row['branch']} is still there")
        # what an earlier attempt left (a dead runner, a run that waits to start, the Studio
        # lease) ends before a new one starts
        self.abort(P, row, f"merge re-requested by {actor}")
        self.tm.resources.release_studio(P, name, "merge re-requested")
        CD.drop(self, P, self.store.track(P.id, name))
        row = self.store.track(P.id, name)
        data = {k: v for k, v in row["data"].items()
                if k not in ("conflict", "decision", "gate", "failed", "merge_wait",
                             "gate_retries", "gate_retry_at", "gate_wait", "gate_told", "merge_bg",
                             "studio_batch", "timeout_retries", "stopped", "ff_blocked", "ff_names",
                             "merge_wait_since", "delivered", "main_dirty", "tested",
                             "candidate_rounds", "candidate_again", "batch_faults",
                             "merge_window_since", "merge_hold_since", "merge_hold_expired",
                             "repair_on_slot", "red_repair", "agreed_at", "agreed_wait",
                             "agreed_review")}
        data.update(merge_stage="wait", merge_requested_by=actor, merge_window_since=self.clock())
        row = self.store.update_track(P.id, name, state="merging", data=data)
        self.store.event(P.id, "", "track_merge_requested", detail={"track": name, "actor": actor})
        return row

    def _attempt_running(self, P, row: dict) -> str:
        """What of this track's merge drives Studio or the checks now ("" = nothing)."""
        data = row.get("data") or {}
        if row.get("state") != "merging":
            return ""
        run = data.get("gate") or {}
        if data.get("merge_stage") == "gate_running" and run.get("pid") and \
                not run.get("result") and self._pid_alive(int(run["pid"])):
            return "its merge gate runs"
        cur = ((data.get("studio_batch") or {}).get("current") or {}).get("sprint")
        if data.get("merge_stage") == "studio_batch" and cur:
            try:
                if self.c.studio_calls._d(P, cur).get("run"):
                    return f"its Studio batch runs {cur}"
            except Exception:                                     # noqa: BLE001
                pass
        return ""

    def abort(self, P, row: dict, why: str) -> None:
        """Stop whatever merge stage is in flight (a track stop)."""
        run = (row.get("data") or {}).get("gate") or {}
        if run.get("pid") and not run.get("result"):
            try:
                self.c.fast_lane._kill_tree(int(run["pid"]))
            except Exception:                                     # noqa: BLE001
                pass
        if (row.get("data") or {}).get("merge_stage") == "rebase":
            _git(row["worktree"], "rebase", "--abort", check=False)
        self._cancel_repair(P, row, why)
        cur = ((row.get("data") or {}).get("studio_batch") or {}).get("current") or {}
        if cur.get("sprint"):
            try:
                self.c.studio_calls.abort(P, cur["sprint"], why)
            except Exception:                                     # noqa: BLE001
                pass

    # ------------------------------------------------------------------ the step

    def step(self, P, row: dict) -> None:
        P = self.tm.main_of(P)
        try:
            self._step(P, row)
        finally:
            CD.settle(self, P)

    def _step(self, P, row: dict) -> None:
        if not row or row.get("state") != "merging":
            return
        data = dict(row.get("data") or {})
        if data.get("host"):
            # Distributed Foundry phase d (design D4): a lane on a slot is brought home first:
            # fetched, its mirror made a full checkout, and from then on merged, repaired and
            # gated exactly as a local track. A slot that is away: the merge waits
            home = self.tm.bring_home(P, row["name"], actor="merge", why="merge")
            if not home.get("ok"):
                self._wait(P, row, home.get("detail") or "the lane is not home yet")
                return
            row = self.store.track(P.id, row["name"]) or row
            data = dict(row.get("data") or {})
        stage = data.get("merge_stage") or "wait"
        if _repair_running(data):
            self._drive_repair(P, row)             # the Lead repairs the conflict
            return
        if data.get("decision") and data["decision"].get("status") == "open":
            return                                 # waiting on the conflict decision
        if LD.half(self, P, row):
            return                                 # a landing that stopped half way is made good first
        if stage in ("wait", "ff") and self._other_checks(P, row):
            return
        if stage == "wait":
            quiet, why = self.tm.main_quiescent(P)
            if not quiet:
                self._wait(P, row, why)
                return
            dirty = self._main_dirty(P)
            if dirty:
                self._wait_dirty(P, row, dirty)
                return
            self._not_dirty(P, row)
            self._set(P, row, merge_stage="rebase", merge_wait=None)
            self._rebase(P, self.store.track(P.id, row["name"]))
        elif stage == "rebase":
            self._rebase(P, row)
        elif stage == "ff" and data.get("ff_blocked"):
            quiet, why = self.tm.main_quiescent(P)
            if not quiet:
                self._wait(P, row, why)
                return
            self._ff(P, row)
        elif stage == "ff":
            at = float(data.get("gate_retry_at") or 0)
            if at and self.clock() < at:
                self._wait(P, row, f"merge retry {data.get('gate_retries')}/"
                                   f"{GATE_TOOLING_RETRIES} after a tooling fault")
                return
            self._ff(P, row)
        elif stage == "gate":
            at = float(data.get("gate_retry_at") or 0)
            if at and self.clock() < at:
                self._wait(P, row, _owner_wait(data["gate_wait"]) if data.get("gate_wait") else
                           f"merge gate retry {data.get('gate_retries')}/"
                           f"{GATE_TOOLING_RETRIES} after a tooling fault")
                return
            self._gate(P, self._bind_head(P, row))
        elif stage == "gate_running":
            self._poll_gate(P, row)
        elif stage == "studio_batch":
            at = float(data.get("gate_retry_at") or 0)
            if at and self.clock() < at:
                self._wait(P, row, _owner_wait(data["gate_wait"]) if data.get("gate_wait") else
                           f"merge Studio batch retry {data.get('gate_retries')}/"
                           f"{GATE_TOOLING_RETRIES} after a tooling fault")
                return
            if data.get("gate_wait"):
                self._set(P, row, gate_wait=None)
            self._batch_step(P, row)
        elif stage == "done":
            self._finish(P, row)

    def _other_checks(self, P, row: dict) -> bool:
        """Another track's merge is checked in the main checkout now: main stays where it is."""
        if not CD.on(self, P) and not self.candidate_on(P):
            return False                       # as before merge_test_first
        busy = self.checks_busy(P, but=row["name"])
        if busy:
            self._wait(P, row, f"track {busy}'s merge is being checked in the main checkout")
        return bool(busy)

    def _set(self, P, row: dict, **kv) -> dict:
        if "merge_stage" in kv:
            kv = {**wait_clock((self.store.track(P.id, row["name"]) or row).get("data") or {},
                               kv["merge_stage"], self.clock()), **kv}
        if "merge_wait" in kv and kv["merge_wait"] is None:
            kv.setdefault("merge_wait_since", None)
        return self.store.merge_track_data(P.id, row["name"], **kv)

    def _bind_head(self, P, row: dict) -> dict:
        """The gate runs on the checkout's HEAD. Main may have moved while the gate waited (for
        the owner, for Studio, for a retry): its verdict is then looked for there, and that HEAD
        must still hold the merge (v0.181.367; v0.181.372: before every start)."""
        data = row.get("data") or {}
        kv: dict = {"gate_wait": None} if data.get("gate_wait") else {}
        old = str(data.get("merge_head") or "")
        try:
            head = P.ws.head()
            if old and head and head != old and not data.get("merge_bg") \
                    and P.ws.is_ancestor(old, head):
                kv["merge_head"] = head
        except Exception:                                         # noqa: BLE001
            pass
        if not kv:
            return row
        self._set(P, row, **kv)
        return self.store.track(P.id, row["name"]) or row

    def _wait(self, P, row: dict, why: str) -> None:
        data = row.get("data") or {}
        if data.get("merge_wait") != why[:300]:
            self._set(P, row, merge_wait=why[:300],
                      merge_wait_since=data.get("merge_wait_since") or self.clock())
            self.store.event(P.id, "", "track_merge_waiting", detail={"track": row["name"],
                                                                      "why": why[:300]})

    def _wait_dirty(self, P, row: dict, dirty: list) -> None:
        """The merge waits for uncommitted files in the main checkout. No sprint runs there now,
        so nobody commits them by itself: after a while the owner is told (v0.181.372)."""
        name = row["name"]
        since = (row.get("data") or {}).get("main_dirty")
        if not since:
            since = self.clock()
            self._set(P, row, main_dirty=since)
            row = self.store.track(P.id, name) or row
        why = "main checkout has uncommitted changes: " + ", ".join(dirty[:4])
        self._wait(P, row, why)
        if self.clock() - float(since) >= FF_BLOCKED_ALERT_S:
            self.c._owner_notice(
                P, f"track:{name}", "main_dirty", why, f"{P.id}: track {name} cannot merge",
                f"{why}. No sprint works there now. Commit them or put them back in "
                f"{P.profile.workspace}; the merge then goes on by itself.")

    def _not_dirty(self, P, row: dict) -> None:
        if (row.get("data") or {}).get("main_dirty"):
            self._set(P, row, main_dirty=None)
            self.store.set_meta(f"owner_notice:{P.id}:track:{row['name']}:main_dirty", "")

    def _main_dirty(self, P) -> list[str]:
        """Tracked files with uncommitted changes in the main checkout. Untracked files
        don't block a fast-forward (git refuses only one that would be overwritten, and
        _ff then waits): AU keeps permanent untracked files (.kilo/TRIAL.md, plans,
        local rules), and counting them parked GF-NAME1's merge forever (2026-10-27)."""
        try:
            return sorted({p for xy, p in P.ws.status() if xy != "??"})
        except Exception as e:                                    # noqa: BLE001
            return [f"(git gives no answer: {' '.join(str(e).split())[:160]})"]

    # ------------------------------------------------------------------ rebase

    def _rebase(self, P, row: dict) -> None:
        wt = row["worktree"]
        base = P.profile.branch
        if not os.path.isdir(wt):
            self.tm.fail(P, row, f"worktree {wt} is gone")
            return
        ref = f"refs/heads/{base}"
        if plain.on(P):
            plain.undo_rebase(wt)
        # 0.146.2: a track that already merged master (to pick up the main sprint's
        # work) must not be rebased: a rebase drops its merge commits and replays the
        # track's commits over master, conflicting by construction (GF-NAME1, Lead
        # case rc-bb1526ee). Master already in the track: nothing to integrate. The
        # track has merge commits: integrate master by merge. Else rebase as before.
        how = "rebase"
        from . import pins as PN
        try:
            plist = PN.for_project(P, self.tm.setting(P, "count_pins"))
        except Exception:                                         # noqa: BLE001
            plist = []
        if _git(wt, "merge-base", "--is-ancestor", ref, "HEAD", check=False).returncode == 0:
            how = "none"
        elif _git(wt, "rev-list", "--merges", "-n", "1", f"{ref}..HEAD",
                  check=False).stdout.strip():
            how = "merge"
        if how != "none":
            cmd = ["rebase", ref] if how == "rebase" else ["merge", "--no-edit", ref]
            r = _git(wt, *cmd, check=False)
            # v0.181.294: only a real conflict is resolved here, and "resolved" must
            # mean master is in the track with nothing left in progress. A rebase that
            # failed for any other reason (a dirty track worktree, a rebase already in
            # progress, an empty pick) used to count as resolved, the ff then failed,
            # and the track rebased -> ff -> wait on every tick with nobody asked.
            if (r.returncode != 0 and _unmerged(wt)
                    and _resolve_memory_conflicts(wt, how, pins=plist)
                    and _integrated(wt, ref)):
                r = _git(wt, "rev-parse", "HEAD", check=False)       # resolved: carry on
            if r.returncode != 0:
                conflicts = _unmerged(wt)
                _git(wt, how, "--abort", check=False)
                self._conflict(P, row, conflicts, (r.stderr or r.stdout)[-800:])
                return
        self._fix_pins(P, row, wt, plist)
        head = _git(wt, "rev-parse", "HEAD").stdout.strip()
        self._set(P, row, merge_stage="ff", rebased_head=head)
        self.store.event(P.id, "", "track_rebased", detail={"track": row["name"], "onto": base,
                                                           "head": head[:12], "how": how})
        self._ff(P, self.store.track(P.id, row["name"]))

    def _fix_pins(self, P, row: dict, wt: str, plist: list) -> list:
        """After the lane holds master: every count pin set to the real count, committed on
        the lane before the merge gate reads it (pins.py). Never raises; a commit that fails
        puts the files back."""
        if not plist:
            return []
        from . import pins as PN
        try:
            changes = PN.fix(wt, plist)
        except Exception as e:                                    # noqa: BLE001
            self.store.event(P.id, "", "count_pins_failed", detail={
                "track": row["name"], "error": f"{type(e).__name__}: {e}"[:300]})
            return []
        if not changes:
            return []
        files = sorted({c["file"] for c in changes})
        sprint = (row.get("sprints") or [row["name"]])[-1]
        what = ", ".join(sorted({f"{c['from']} -> {c['to']}" for c in changes}))
        _git(wt, "add", "--", *files, check=False)
        r = _git(wt, "commit", "-m", f"{sprint}: count pins set to the real counts ({what})",
                 "--", *files, check=False)
        if r.returncode != 0:
            _git(wt, "reset", "-q", "--", *files, check=False)
            _git(wt, "checkout", "--", *files, check=False)
            self.store.event(P.id, "", "count_pins_failed", detail={
                "track": row["name"], "error": (r.stderr or r.stdout or "")[-300:]})
            return []
        self.store.event(P.id, "", "count_pins_fixed", detail={
            "track": row["name"], "changes": changes[:20], "digest": True,
            "text": f"lane {row['name']}: count pins set to the real counts ({what}) in "
                    f"{', '.join(files)}"})
        return changes

    def _conflict(self, P, row: dict, files: list[str], log: str) -> None:
        """A rebase conflict: a Lead repair in the worktree when the lead manager
        offers one (`open_track_repair`), then a decision whose default is to stop
        the track (applied after [automation] decision_timeout_minutes)."""
        repair = None
        lead = getattr(self.c, "lead", None)
        fn = getattr(lead, "open_track_repair", None) if lead is not None else None
        if callable(fn):
            try:
                repair = fn(P, row, files)
            except Exception as e:                                # noqa: BLE001
                repair = {"error": f"{type(e).__name__}: {e}"[:300]}
        if repair is not None and not isinstance(repair, dict):
            repair = {"error": str(repair)[:300]}
        running = bool(repair and repair.get("status") == "running" and repair.get("case_id")
                       and not repair.get("error"))
        if repair and not running and not repair.get("error"):
            repair = {**repair, "error": "the Lead repair did not start"}
        now = self.clock()
        q = (f"Track {row['name']} does not rebase onto {P.profile.branch}: conflicts in "
             f"{', '.join(files[:6]) or 'unknown files'}.")
        if running:
            q += (f" The Lead is repairing it in the track worktree (case {repair['case_id']}); "
                  f"by default the merge retries when that repair finishes.")
        elif repair:
            q += f" No Lead repair: {str(repair.get('error'))[:200]}."
        decision = self._decision(P, q + " What now?", running, now)
        self._set(P, row, merge_stage="wait",
                  conflict={"files": files[:40], "log": log, "ts": now,
                            "lead_repair": repair or "no lead repair available"},
                  decision=decision)
        self.store.event(P.id, "", "track_conflict", detail={
            "track": row["name"], "files": files[:20], "decision": decision["id"],
            "default": decision["default"], "lead_repair": running,
            **({"lead_case": repair["case_id"]} if running else {})})

    def _decision(self, P, question: str, repairing: bool, now: float) -> dict:
        timeout = float(self.tm.setting(P, "decision_timeout_minutes") or 0)
        opts = [o for o in DECISION_OPTIONS if repairing or o != DECISION_AFTER_REPAIR]
        return {"id": "trd-" + secrets.token_hex(4), "status": "open", "question": question,
                "options": opts,
                "default": DECISION_AFTER_REPAIR if repairing else DECISION_DEFAULT,
                "opened_ts": now, "deadline_ts": (now + timeout * 60) if timeout else None}

    def _lead(self):
        return getattr(self.c, "lead", None)

    def _drive_repair(self, P, row: dict) -> None:
        """One step of the conflict's Lead repair: done -> the merge retries (stage wait,
        the conflict and its decision cleared); failed -> the decision applies (its default
        becomes "stop this track"; a decision already answered by waiting for the repair is
        opened again)."""
        data = dict(row.get("data") or {})
        lr = _repair_running(data) or {}
        fn = getattr(self._lead(), "track_repair_step", None)
        try:
            res = fn(P, lr) if callable(fn) else {"status": "failed",
                                                  "error": "no lead manager to run the repair"}
        except Exception as e:                                    # noqa: BLE001
            res = {"status": "failed", "error": f"{type(e).__name__}: {e}"[:300]}
        st = (res or {}).get("status")
        if st == "running":
            return
        now = self.clock()
        conflict = dict(data.get("conflict") or {})
        if st == "done":
            self._set(P, row, merge_stage="wait", merge_wait=None, conflict=None, decision=None,
                      lead_repaired={"case_id": lr.get("case_id"), "head": res.get("head"),
                                     "files": conflict.get("files"), "ts": now})
            self.store.event(P.id, "", "track_lead_repaired", detail={
                "track": row["name"], "case_id": lr.get("case_id"),
                "head": str(res.get("head") or "")[:12],
                "files": (conflict.get("files") or [])[:20]})
            return
        err = str((res or {}).get("error") or "the Lead repair failed")[:400]
        conflict["lead_repair"] = {**lr, "status": "failed", "error": err, "ended_ts": now}
        d = dict(data.get("decision") or {})
        note = f" The Lead repair (case {lr.get('case_id')}) failed: {err[:200]}."
        if d.get("status") == "open":
            d.update(options=[o for o in DECISION_OPTIONS if o != DECISION_AFTER_REPAIR],
                     default=DECISION_DEFAULT, question=str(d.get("question") or "") + note)
        else:
            files = ", ".join((conflict.get("files") or [])[:6]) or "unknown files"
            d = self._decision(P, f"Track {row['name']} does not rebase onto "
                                  f"{P.profile.branch}: conflicts in {files}." + note
                                  + " What now?", False, now)
        self._set(P, row, conflict=conflict, decision=d)
        self.store.event(P.id, "", "track_lead_repair_failed", detail={
            "track": row["name"], "case_id": lr.get("case_id"), "error": err,
            "decision": d.get("id"), "default": d.get("default")})

    def _cancel_repair(self, P, row: dict, why: str) -> None:
        """A running Lead repair of this track's conflict is cancelled (the worktree goes
        back to the track's head): the track is stopped, re-requested or decided otherwise."""
        lr = _repair_running((row or {}).get("data") or {})
        if not lr:
            return
        fn = getattr(self._lead(), "cancel_track_repair", None)
        if callable(fn):
            try:
                fn(P, lr, why)
            except Exception as e:                                # noqa: BLE001
                self.store.event(P.id, "", "warning", detail={
                    "track_repair_cancel": f"{type(e).__name__}: {e}"[:300]})
        conflict = dict(((row.get("data") or {}).get("conflict")) or {})
        conflict["lead_repair"] = {**lr, "status": "cancelled", "error": why[:300]}
        self._set(P, row, conflict=conflict)

    def _unmerged_notice(self, P, row: dict, actor: str, d: dict) -> None:
        """The track stops with finished work that never reached master: an alert the
        control center raises (and pushes: self_repair_exhausted), naming those sprints."""
        done = [s for s in row.get("sprints") or []
                if (self.store.task(P.id, s) or {}).get("state") == S.COMPLETE]
        if not done:
            return
        conflict = (row.get("data") or {}).get("conflict") or {}
        lr = conflict.get("lead_repair")
        why = (lr.get("error") if isinstance(lr, dict) else lr) or "no Lead repair"
        text = (f"Track {row['name']}: the merge conflict is still unresolved ({actor}): the work "
                f"of COMPLETE sprint(s) {', '.join(done)} did NOT reach {P.profile.branch} "
                f"(branch {row.get('branch')} kept at {row.get('worktree')}; Lead repair: "
                f"{str(why)[:200]}). Re-request the merge (`tracks merge`) once the conflict "
                f"is resolved, or merge it by hand.")
        self.store.event(P.id, done[-1], "operator_notice", detail={
            "text": text[:600], "alert_class": "self_repair_exhausted",
            "category": "track_work_unmerged", "track": row["name"], "unmerged_sprints": done,
            "branch": row.get("branch"), "decision": d.get("id"),
            "conflict_files": (conflict.get("files") or [])[:20]})

    def _finished(self, P, row: dict) -> bool:
        """Every sprint of the track is COMPLETE: its work exists only on the branch."""
        sprints = list((row or {}).get("sprints") or [])
        return bool(sprints) and all((self.store.task(P.id, s) or {}).get("state") == S.COMPLETE
                                     for s in sprints)

    def decide(self, P, name: str, option: str, actor: str) -> dict:
        if option in (ON_MAIN_ALREADY, NOT_ON_MAIN):
            return self.mark_delivered(P, name, actor, option == ON_MAIN_ALREADY)
        P = self.tm.main_of(P)
        row = self.store.track(P.id, name)
        if row is None:
            raise TrackError(f"no track {name}")
        d = (row["data"] or {}).get("decision") or {}
        if d.get("status") != "open":
            raise TrackError(f"track {name} has no open decision")
        option = str(option or d.get("default") or DECISION_DEFAULT)
        opts = [o for o in (d.get("options") or DECISION_OPTIONS) if o in DECISION_OPTIONS]
        if option not in opts:
            raise TrackError(f"option must be one of {', '.join(opts)}")
        if option == DECISION_DEFAULT and actor == TIMEOUT_ACTOR and self._finished(P, row):
            n = int((row["data"] or {}).get("timeout_retries") or 0)
            if n < TIMEOUT_RETRIES:
                option = "retry the merge"
                self._set(P, row, timeout_retries=n + 1)
                self.store.event(P.id, "", "track_timeout_retry", detail={
                    "track": name, "retry": n + 1, "of": TIMEOUT_RETRIES})
            else:
                self._unmerged_notice(P, self.store.track(P.id, name), actor, d)
                option = "keep the branch, no merge"
            row = self.store.track(P.id, name)
        d = {**d, "status": "answered", "answer": option, "by": actor, "answered_ts": self.clock()}
        self._set(P, row, decision=d)
        self.store.event(P.id, "", "track_decision", detail={"track": name, "option": option,
                                                            "actor": actor})
        if option == DECISION_AFTER_REPAIR and _repair_running(row["data"] or {}):
            return self.store.track(P.id, name)  # step drives the repair, then retries
        if option != DECISION_AFTER_REPAIR:
            self._cancel_repair(P, self.store.track(P.id, name), f"decision: {option}")
        if option == DECISION_DEFAULT:
            if actor == TIMEOUT_ACTOR:
                self._unmerged_notice(P, self.store.track(P.id, name), actor, d)
            return self.tm.stop(P, name, actor, "merge conflict")
        if option == DECISION_AFTER_REPAIR:
            option = "retry the merge"           # the repair is over: a plain retry
        if option == "retry the merge":
            self._set(P, row, merge_stage="wait", conflict=None, decision=None)
            return self.store.track(P.id, name)
        self._set(P, row, merge_stage=None)
        return self.tm.fail(P, self.store.track(P.id, name), "merge declined: branch kept")

    def sweep_decisions(self, P) -> None:
        now = self.clock()
        for row in self.store.tracks(P.id):
            d = (row.get("data") or {}).get("decision") or {}
            dl = d.get("deadline_ts")
            if d.get("status") == "open" and dl and now >= float(dl):
                try:
                    self.decide(P, row["name"], d.get("default") or DECISION_DEFAULT,
                                TIMEOUT_ACTOR)
                except TrackError:
                    pass

    # ------------------------------------------------------------------ fast-forward

    def _ff(self, P, row: dict) -> None:
        main = P.profile.workspace
        base = P.profile.branch
        cur = _git(main, "rev-parse", "--abbrev-ref", "HEAD", check=False).stdout.strip()
        if cur != base:
            self._wait(P, row, f"main checkout is on {cur}, not {base}")
            return
        pre = P.ws.head()
        tip = _git(main, "rev-parse", f"refs/heads/{row['branch']}", check=False).stdout.strip()
        # v0.181.368: every step of this track into main as [main before, branch head], on record
        # before main moves: a coordinator that stops between the two, a merge asked for again
        # and one with a repair on top all find every file the track brought (_merged_files)
        data = row.get("data") or {}
        spans = [list(x) for x in data.get("ff_spans") or []]
        if not spans and data.get("merge_base") and data.get("merge_head") not in (
                None, "", data.get("merge_base")):
            spans = [[data["merge_base"], data["merge_head"]]]       # a merge from before this
        if tip and tip != pre and [pre, tip] not in spans and P.ws.is_ancestor(pre, tip):
            spans.append([pre, tip])
        if spans != data.get("ff_spans"):
            self._set(P, row, ff_spans=spans)
            row = self.store.track(P.id, row["name"]) or row
        cand = CD.start(self, P, {**row, "data": data}, pre, tip)
        if cand:                                  # tested first: main moves when it is green
            r = _git(main, "rev-parse", "HEAD", check=False)
        elif plain.on(P):                         # only a commit main has already passes untested
            r = _git(main, "merge-base", "--is-ancestor", tip or row["branch"], "HEAD", check=False)
        else:
            r = LD.land(self, P, row, pre, tip if [pre, tip] in spans else "",
                        f"refs/heads/{row['branch']}", _git)
            if r is None:
                return                             # not yet: the track says why
        if r.returncode != 0 and tip and P.ws.head() == pre and P.ws.is_ancestor(pre, tip):
            # main did not move, so a rebase changes nothing: something else is in the way
            # (an untracked file the track adds). The same step is tried again, and a person
            # is told after a while (v0.181.372: it went round for ever without a word)
            err = (r.stderr or r.stdout).strip()
            self._ff_blocked(P, row, err, LD.standing(P, pre, tip, err))
            return
        if r.returncode != 0:
            # master moved under us (a main sprint committed): rebase again. This step did not
            # happen, so it is not on record (its commits are rewritten by the rebase)
            self._set(P, row, merge_stage="wait", ff_blocked=None, ff_names=None,
                      ff_spans=[x for x in spans if x != [pre, tip] or x in (
                          data.get("ff_spans") or [])])
            self.store.event(P.id, "", "track_ff_retry", detail={
                "track": row["name"], "error": (r.stderr or r.stdout)[-300:]})
            return
        post = tip if cand else P.ws.head()
        try:
            # 2026-10-29 mv2-1: a merge re-requested after a red Studio batch found its commits
            # already on master, saw 0 files and passed "no code files": all steps count
            files = sorted({f for a, b in spans for f in P.ws.changed_files(a, b)})
            shas = [sha for a, b in reversed(spans) for sha, _ in P.ws.commits(a, b)]
        except Exception as e:                                    # noqa: BLE001
            self._tooling_fault(P, row, "the merged commits could not be read: "
                                        f"{type(e).__name__}: {e}"[:300], stage="ff")
            return
        if not cand:
            self._exempt_for_main(P, shas)
        if spans:
            # the first step: a red gate and a small fix after it are checked together, and
            # nothing new landed when the merge was asked for again (v0.181.372)
            pre = spans[0][0]
        # merged_files is for the page and is cut; _merged_files reads the whole list
        self._set(P, row, merge_stage="gate", merge_base=pre, merge_head=post,
                  ff_blocked=None, ff_names=None, merge_wait=None,
                  merged_files=files[:400], merged_total=len(files), merged_commits=shas[:200],
                  **({"candidate": cand} if cand else {}))
        if cand:
            self.store.event(P.id, "", "track_candidate", detail={
                "track": row["name"], "main": cand["base"][:12], "tip": tip[:12],
                "files": len(files), "commits": len(shas)})
            more = CD.go_on(self, P, self.store.track(P.id, row["name"]))
            self._set(P, row, tested=None, **more)
            if more:
                return
        else:
            self.store.event(P.id, "", "track_fast_forwarded", detail={
                "track": row["name"], "from": pre[:12], "to": post[:12], "files": len(files),
                "commits": len(shas)})
        self._gate(P, self.store.track(P.id, row["name"]))

    def _ff_blocked(self, P, row: dict, error: str, names=()) -> None:
        """`names`: the files that stand in the way, when they are known (landing.moved)."""
        name = row["name"]
        if (list(names) or None) != (row.get("data") or {}).get("ff_names"):
            self._set(P, row, ff_names=list(names) or None)
        since = (row.get("data") or {}).get("ff_blocked") or self.clock()
        why = f"git cannot move {P.profile.branch} to the track: {' '.join(error.split())[:220]}"
        if not (row.get("data") or {}).get("ff_blocked"):
            self._set(P, row, ff_blocked=since)
            row = self.store.track(P.id, name) or row
        self._wait(P, row, why)
        if self.clock() - float(since) >= FF_BLOCKED_ALERT_S:
            self.c._owner_notice(
                P, f"track:{name}", "ff_blocked", why, f"{P.id}: track {name} cannot merge",
                f"{why}. The finished work stays on branch {row.get('branch')}. Move or remove "
                f"what git names in {P.profile.workspace}; the merge then goes on by itself.")

    def _exempt_for_main(self, P, shas: list[str]) -> None:
        """B1: the merge commits count as the coordinator's for every open main
        task, so its scope checks never charge the merged files to the agent."""
        from .. import bookkeeping as BK
        if not shas:
            return
        for t in self.tm.main_tasks(P):
            if t["state"] in S.TERMINAL:
                continue
            kept = list((t.get("data") or {}).get(BK.KEY) or []) + shas
            self.store.merge_data(P.id, t["task_id"], **{BK.KEY: kept[-BK.MAX_KEPT:]})

    # ------------------------------------------------------------------ the gate

    def _merged_files(self, P, row: dict) -> list[str]:
        """Every file this merge brought into main, from git, never from the cut list on the
        track's record. Raises when git cannot say: an unknown list is a fault to try again,
        not a merge without code (v0.181.368)."""
        data = row.get("data") or {}
        head = str(data.get("merge_head") or "") or P.ws.head()
        base = str(data.get("merge_base") or "")
        spans = list(data.get("ff_spans") or [])
        if not spans and base and base != head:
            spans = [[base, head]]
        if not spans:
            # main already held the branch and nothing recorded where it was before: from each
            # sprint's own base (too many files is safe, too few is not)
            for s in row.get("sprints") or []:
                t = self.store.task(P.id, s) or {}
                b = (t.get("data") or {}).get("task_base") or t.get("base_sha")
                if b and P.ws.is_ancestor(b, head):
                    spans.append([b, head])
        if not spans:
            raise GitError(f"what track {row['name']} merged is not on record")
        # a gate that waits asks on every tick, and commits do not change
        key = (P.id, row["name"])
        seen = self.__dict__.setdefault("_files_of", {})
        if (seen.get(key) or (None,))[0] != spans:
            seen[key] = (spans, sorted({f.replace("\\", "/") for a, b in spans
                                        for f in P.ws.changed_files(a, b)}))
        return list(seen[key][1])

    def _spec(self, P, row: dict):
        last = row["sprints"][-1]
        whole = getattr(P.adapter, "merge_spec", None)    # v0.181.432: an adapter that judges a merge by
        if callable(whole):                               # all its sprints (projects/software)
            return whole(list(row["sprints"]))
        return P.adapter.describe(last)

    def _studio_gate(self, P, row: dict) -> bool:
        """Does the merge result need the studio_gate runner (Studio)?"""
        needs = row.get("needs") or []
        if "studio" not in needs:
            return False
        try:
            from ..fast_lane import settings
            return bool(str(settings(P).get("gate_module") or "").strip()) and \
                any(self.c.fast_lane.on(P, s) for s in row["sprints"])
        except Exception:                                         # noqa: BLE001
            return False

    def _gate(self, P, row: dict) -> None:
        data = row.get("data") or {}
        head = data.get("merge_head") or P.ws.head()
        base = data.get("merge_base") or head
        try:
            spec = self._spec(P, row)
        except Exception as e:                                    # noqa: BLE001
            self.tm.fail(P, row, f"merge gate: no spec for {row['sprints'][-1]}: {e}")
            return
        if self._carried(P, row, spec, head):
            self._set(P, row, merge_stage="done", gate={"result": PASS, "carried": True})
            self.store.event(P.id, "", "track_gate_carried", detail={"track": row["name"],
                                                                     "head": head[:12]})
            self._finish(P, self.store.track(P.id, row["name"]))
            return
        try:
            files = [f for f in self._merged_files(P, row) if plain.on(P) or not f.startswith("docs/")]
        except Exception as e:                                    # noqa: BLE001
            self._tooling_fault(P, row, "the list of merged files could not be read: "
                                        f"{type(e).__name__}: {e}"[:300])
            return
        if not files:
            self._set(P, row, merge_stage="done", gate={"result": PASS, "note": "no code files"})
            self._finish(P, self.store.track(P.id, row["name"]))
            return
        if not data.get("merge_bg"):
            # v0.181.372: while the gate waited (for Studio, for a retry) a main sprint may have
            # started: its half-written files are not what this gate judges
            quiet, why = self.tm.main_quiescent(P)
            if not quiet:
                self._wait(P, row, why)
                return
            # (no gate reads the documents: checks_busy)
            dirty = [f for f in self._main_dirty(P) if not f.startswith("docs/")]
            if dirty:
                self._wait_dirty(P, row, dirty)
                return
            self._not_dirty(P, row)
            if self._other_checks(P, row):
                return
        if self._studio_gate(P, row):
            ok, why = self.tm.resources.admit_studio(P, row["name"], "merge gate")
            if not ok:
                self._wait(P, row, f"Studio: {why}")
                return
            if not CD.enter(self, P, row):
                if not CD.of(self.store.track(P.id, row["name"])).get("hold_until"):
                    self.tm.resources.release_studio(P, row["name"], "merge gate waits")
                return
            spec = self._merged_spec(P, row, spec)
            if spec is None:
                return
            run_id = f"{row['name']}-{head[:12]}-{secrets.token_hex(6)}"
            fl = self.c.fast_lane
            from ..adapters.base import evidence_dir
            edir = evidence_dir(self.c.state_dir, P.id, f"track-{row['name']}", head)
            log = os.path.join(edir, "merge_gate.log")
            try:
                cmd = fl._command(P, spec.task_id, files, run_id)
                from .. import gate_results as GR
                proc = fl._spawn(cmd, log, run_id, GR.allowed(self.store, P, spec.task_id))
            except OSError as e:
                self.tm.resources.release_studio(P, row["name"], "gate could not start")
                self._tooling_fault(P, row, f"merge gate could not start: {e}")
                return
            self._set(P, row, merge_stage="gate_running", merge_wait=None,
                      gate={"head": head, "started": self.clock(), "wall": time.time(),
                            "pid": proc.pid, "log": log, "run_id": run_id, "files": files[:40],
                            "sprint": spec.task_id, "studio": True, "signed": fl._signs(P)})
            self.store.event(P.id, "", "track_gate_started", detail={
                "track": row["name"], "head": head[:12], "pid": proc.pid, "files": files[:40]})
            return
        # no Studio: the adapter's checks on the merged head, in the background
        # (E, 2026-10-28: bg_checks kind "merge"; the tick goes on, main sessions wait)
        if data.get("merge_bg") and self._left_candidate(P, row):
            return
        if not data.get("merge_bg"):
            if not CD.enter(self, P, row):
                return
            spec = self._merged_spec(P, row, spec)
            if spec is None:
                return
        st, val = self._bg_verify(P, self.store.track(P.id, row["name"]) or row, spec, head, base)
        if st != "done" or self._left_candidate(P, row):
            return
        if isinstance(val, BaseException):
            self._tooling_fault(P, self.store.track(P.id, row["name"]) or row,
                                f"merge gate error: {type(val).__name__}: {val}")
            return
        results = list(val or [])
        row = self.store.track(P.id, row["name"]) or row
        vid = self.store.save_verification(P.id, f"track:{row['name']}", head, "merge", results)
        bad = [r for r in results if r.required and r.result in (FAIL, UNKNOWN)]
        # 2026-10-29 GF-SEC1 (tier A on a backend track): the gate verdict, boot lines and
        # evidence log only exist after the merge's Studio batch, which runs after this gate;
        # with a batch planned those checks are owed to it, never a red merge gate
        plan = self._batch_plan(P, row)
        owed = [r for r in bad if plan and _studio_owned(r.check)]
        # 2026-11-04 GF-OPS1 (tier A, Open Cloud only, on track gpt-7): its sprint checks
        # left GATE/BOOT/EVIDENCE to this gate, but no suite of its own and no regression
        # row maps to the merged files, so no Studio run is ever planned and the gate went
        # red on a GATE line nothing could write. No Studio run owed -> those rows waive.
        free = [] if plan else self._studio_free.get((P.id, row["name"])) or []
        waived = [r for r in bad if free and _studio_owned(r.check)]
        bad = [r for r in bad if r not in owed and r not in waived]
        rec = {"head": head, "result": FAIL if bad else PASS, "verification_id": vid,
               "owed_to_studio_batch": [r.check for r in owed],
               "waived_no_studio_run": [r.check for r in waived],
               "checks": {r.check: r.result for r in results}, "studio": False,
               "findings": failed_findings([r for r in bad if r.result == FAIL])[:20]}
        if bad and all(r.result == UNKNOWN for r in bad):
            self._set(P, row, gate=rec)
            self._tooling_fault(P, self.store.track(P.id, row["name"]) or row,
                                "merge gate checks could not run: " + "; ".join(
                                    f"{r.check} ({(r.detail or '').splitlines()[0][:120]})"
                                    if r.detail else r.check for r in bad[:3]))
            return
        if bad:
            self._gate_red(P, row, rec, rec["findings"][:3] or [
                f"{r.check} {r.result}" for r in bad[:3]])
            return
        if plan:
            # a merge tested again after main moved keeps the count of its Studio faults
            self._set(P, row, merge_stage="studio_batch", gate=rec,
                      gate_retries=int(data.get("batch_faults") or 0) if CD.of(row) else 0,
                      gate_retry_at=None,
                      studio_batch={"sprints": plan, "results": [], "current": None,
                                    "leased": False, "head": head})
            self.store.event(P.id, "", "track_studio_batch_planned", detail={
                "track": row["name"], "runs": [{"sprint": x["sprint"], "covers": x["covers"]} for x in plan]})
            self._batch_step(P, self.store.track(P.id, row["name"]))
            return
        self._set(P, row, merge_stage="done", gate=rec)
        self._finish(P, self.store.track(P.id, row["name"]))

    def _merged_spec(self, P, row: dict, spec):
        """The merged plan's sprint, not the one main still has. None: it cannot be read, and
        the track failed."""
        if not CD.of(row):
            return spec
        try:
            return self._spec(P, row)
        except Exception as e:                                    # noqa: BLE001
            self.tm.resources.release_studio(P, row["name"], "no plan to check")
            self.tm.fail(P, row, f"merge gate: the merged plan has no readable "
                                 f"{row['sprints'][-1]}: {type(e).__name__}: {e}"[:400])
            return None

    def _left_candidate(self, P, row: dict) -> bool:
        """Someone took the main checkout off the candidate while its checks ran: they read other
        files, so what they say is thrown away and they start again."""
        row = self.store.track(P.id, row["name"]) or row
        cand = {} if plain.on(P) else CD.of(row)
        if not cand or CD.current(P) == cand["branch"]:
            return False
        self.c.bg_checks.drop(lambda k: tuple(k[:3]) != (P.id, f"track:{row['name']}", "merge"))
        self._set(P, row, merge_bg=None)
        self._wait(P, self.store.track(P.id, row["name"]) or row,
                   f"the main checkout left {cand['branch']} while its checks ran: they start again")
        return True

    def _gate_red(self, P, row: dict, rec: dict, said: list) -> None:
        self._set(P, row, gate=rec, merge_stage=None, merge_bg=None)
        row = self.store.track(P.id, row["name"])
        if CD.of(row) and CD.reopen(self, P, row, [{
                "sprint": row["sprints"][-1], "result": FAIL, "failures": rec["findings"] or said}]):
            return
        self.tm.fail(P, row, "merge gate red: " + "; ".join(said)
                     + (" (main does not have this code)" if CD.of(row) else ""))

    def _carried(self, P, row: dict, spec, head: str) -> bool:
        """The last sprint's own green gate still describes the merged head (master
        did not move; only evidence / coordinator commits since): no second run."""
        fl = self.c.fast_lane
        try:
            rec = fl._fl(P, spec.task_id)
        except Exception:                                         # noqa: BLE001
            return False
        run = (rec or {}).get("run") or {}
        gate_head = str(run.get("head") or "")
        if not gate_head or not run.get("run_id"):
            return False
        try:
            from ..fast_lane import _read_json, _verdict_copy, effective_result
            v = fl._check_verdict(spec.task_id, run, _read_json(_verdict_copy(run)))
            if v is None or effective_result(v) != PASS:
                return False
            return bool(fl._carries(P, spec, gate_head, head, v))
        except Exception:                                         # noqa: BLE001
            return False

    def _poll_gate(self, P, row: dict) -> None:
        run = dict((row.get("data") or {}).get("gate") or {})
        fl = self.c.fast_lane
        from ..fast_lane import _read_json, verdict_rel
        # asked BEFORE the verdict is read: a runner that ends between the two is then read
        # with its last line, never taken for one that ended without a verdict
        alive = run.get("pid") and self._pid_alive(int(run["pid"]))
        path = os.path.join(P.profile.workspace, *verdict_rel(run["sprint"], run["head"]).split("/"))
        v = fl._check_verdict(run["sprint"], run, _read_json(path))
        from .. import gate_results
        if v is not None and not gate_results.vouched(run, v):
            v = None                     # not what the runner printed (or not printed yet)
        if v is None:
            over = self.clock() - float(run.get("started") or 0) > \
                self.tm.resources.max_minutes(P) * 60
            if alive:
                if over and not run.get("over_noted"):
                    # never interrupted mid-run; noted, and the lease shows as over
                    self._set(P, row, gate={**run, "over_noted": True})
                    self.store.event(P.id, "", "track_gate_over_lease", detail={
                        "track": row["name"], "minutes": self.tm.resources.max_minutes(P)})
                return
            self.tm.resources.release_studio(P, row["name"], "runner ended without a verdict")
            self._set(P, row, gate={**run, "result": "ERROR"})
            self._tooling_fault(P, self.store.track(P.id, row["name"]) or row,
                                "merge gate: the runner ended without a verdict", run)
            return
        self.tm.resources.release_studio(P, row["name"], f"gate {v.get('result')}")
        gate_results.record(self.store, P.id, run["sprint"], v)
        from ..fast_lane import effective_result, failed_check_lines, tooling_reasons
        res = effective_result(v)
        if str(v.get("result") or "").upper() in ("ERROR", "UNKNOWN") or res == "ERROR":
            self._set(P, row, gate={**run, "result": "ERROR", "finished": self.clock(),
                                    "findings": failed_check_lines(v)[:20]})
            self._tooling_fault(P, self.store.track(P.id, row["name"]) or row,
                                f"merge gate: the runner reported {v.get('result')}: "
                                + "; ".join(tooling_reasons(v, 2)), run)
            return
        rec = {**run, "result": res, "finished": self.clock(),
               "findings": failed_check_lines(v)[:20] if res != PASS else []}
        if res != PASS:
            self._gate_red(P, row, rec, rec["findings"][:3])
            return
        self._set(P, row, gate=rec, merge_stage="done")
        self.store.event(P.id, "", "track_gate_green", detail={"track": row["name"],
                                                               "head": run["head"][:12]})
        self._finish(P, self.store.track(P.id, row["name"]))

    # ------------------------------------------------------------------ the Studio batch

    def _batch_on(self, P) -> bool:
        if plain.on(P):
            return False
        try:
            return bool(self.tm.setting(P, "merge_studio_batch"))
        except (KeyError, TypeError):
            return True

    def _batch_plan(self, P, row: dict) -> list:
        """The runs of the batch. Each covered sprint ([studio_calls]) with suites of its
        own (studio_calls.default_request: its last host-half parameters, else its own
        suites) runs them, in track order. The covered sprints with none (Blender sprints
        built Studio-free) share ONE full regression on the merged result at the end,
        run as the track's last sprint (`covers` names them): one full regression per
        merge, never one per asset."""
        self._studio_free.pop((P.id, row["name"]), None)
        if not self._batch_on(P):
            return []
        fn = getattr(P.profile, "studio_calls_task", None)
        sc = getattr(self.c, "studio_calls", None)
        if not callable(fn) or sc is None:
            return []
        from ..studio_calls import DEFAULT_FILES, PATH_RE, _studio_rank, code_tier
        try:
            files = [f for f in self._merged_files(P, row) if not f.startswith("docs/")]
        except Exception:                                         # noqa: BLE001
            files = None                 # unknown: the full regression below
        code, files = files, sorted((f for f in files or [] if PATH_RE.fullmatch(f)),
                                    key=_studio_rank)[:200]     # what Studio loads first
        plan, bare = [], []
        for sid in row["sprints"]:
            try:
                spec = P.adapter.describe(sid)
            except Exception:                                     # noqa: BLE001
                spec = None
            tier = sc._tier(P, sid, spec)
            if not fn(sid, tier):
                continue
            req = None
            if spec is not None:
                try:
                    req = sc.default_request(P, sid, spec)
                except Exception:                                 # noqa: BLE001
                    req = None
            if req is None:
                bare.append(sid)
                continue
            req = {**req, "files": list(req.get("files") or []) or files or list(DEFAULT_FILES)}
            plan.append({"key": sid, "sprint": sid, "tier": tier, "req": req, "covers": [sid]})
        if bare:
            last = row["sprints"][-1]
            tier = code_tier(sc._tier(P, last))
            reg = "full" if code is None else self._batch_regression(P, code)
            if reg:
                plan.append({"key": "regression", "sprint": last, "tier": tier, "covers": bare,
                             "req": {"suites": [], "regression": reg, "tier": tier,
                                     "rerun": "failed", "files": files or list(DEFAULT_FILES)}})
            else:
                self._studio_free[(P.id, row["name"])] = list(bare)
                self.store.event(P.id, "", "track_studio_batch_no_rows", detail={
                    "track": row["name"], "covers": bare,
                    "why": "no regression row maps to the merged files"})
        return plan

    def _batch_regression(self, P, files: list) -> str:
        """The rows the merged files touch (the project runner's merge_regression), else
        "full" when the runner cannot say. 2026-10-29: a full regression failed the
        assets-local merge on 20 legacy rows its files never touch."""
        try:
            import importlib
            from ..studio_calls import settings as sc_settings
            mod = importlib.import_module(str(sc_settings(P)["runner_module"]).strip())
            fn = getattr(mod, "merge_regression", None)
            if not callable(fn):
                return "full"
            return str(fn(P.profile.workspace, files) or "")
        except Exception:                                         # noqa: BLE001
            return "full"

    def _batch_minutes(self, P, n: int) -> float:
        try:
            m = float(self.tm.setting(P, "merge_studio_batch_max_minutes") or 0)
        except (KeyError, TypeError, ValueError):
            m = 0.0
        return m if m > 0 else self.tm.resources.max_minutes(P) * max(1, n)

    def _batch_set(self, P, row: dict, batch: dict, **kv) -> dict:
        return self._set(P, row, studio_batch=batch, **kv)

    def _batch_step(self, P, row: dict) -> None:
        """One step of the merge Studio batch: take (or keep) the Studio lease, start the
        next sprint's scripted run, poll the running one, record its outcome; when every
        sprint ran, the merge completes or the track fails naming the red sprints."""
        name = row["name"]
        batch = dict((row.get("data") or {}).get("studio_batch") or {})
        plan = list(batch.get("sprints") or [])
        if not batch.get("current"):
            batch = self._batch_of_now(P, row, batch)
        done = {r.get("key") or r["sprint"] for r in batch.get("results") or []}
        todo = [x for x in plan if (x.get("key") or x["sprint"]) not in done]
        if not todo:
            self._batch_end(P, row, batch)
            return
        sc = self.c.studio_calls
        if not batch.get("leased") and self._other_checks(P, row):
            return
        ok, why = self.tm.resources.admit_studio(P, name, "merge Studio batch",
                                                 minutes=self._batch_minutes(P, len(plan)))
        if not ok:
            self._wait(P, row, f"Studio: {why}")
            return
        if not CD.enter(self, P, row):
            # the merged code cannot be checked out yet: Studio is free for main meanwhile
            now = self.store.track(P.id, name) or row
            if not CD.of(now).get("hold_until"):
                self.tm.resources.release_studio(P, name, "merge Studio batch waits")
                if ((now.get("data") or {}).get("studio_batch") or {}).get("leased"):
                    self._batch_set(P, now, {**now["data"]["studio_batch"], "leased": False})
            return
        if not batch.get("leased"):
            batch.update(leased=True, lease_started=self.clock())
            self._batch_set(P, row, batch, merge_wait=None)
            self.store.event(P.id, "", "track_studio_batch_started", detail={
                "track": name, "sprints": [x["sprint"] for x in todo]})
        item = todo[0]
        sid, key = item["sprint"], item.get("key") or item["sprint"]
        t = self.store.task(P.id, sid)
        if t is None:
            batch["results"] = list(batch.get("results") or []) + [
                {"sprint": sid, "key": key, "covers": item.get("covers") or [sid],
                 "result": "SKIPPED",
                 "why": "not a coordinator task"}]
            self._batch_set(P, row, batch)
            self._batch_step(P, self.store.track(P.id, name))
            return
        cur = dict(batch.get("current") or {})
        d = sc._d(P, sid)
        outcome = None
        if cur.get("key", cur.get("sprint")) != key:
            if not d.get("run") and (d.get("pending") or {}).get("track") == name:
                # this batch asked for it and stopped before it noted that (v0.181.372)
                d.pop("pending", None)
                sc._save(P, sid, d)
            if d.get("run") or d.get("pending"):
                self._wait(P, row, f"merge Studio batch: {sid} already has a scripted run")
                return
            cur = {"sprint": sid, "key": key, "since": self.clock(),
                   "before": (d.get("last") or {}).get("run_id") or "",
                   "dirty": self._outputs_before(P, sid)}
            batch["current"] = cur               # first: a run nobody waits for blocks Studio
            self._batch_set(P, row, batch)
            d["pending"] = {"req": dict(item["req"]), "session_id": "", "track": name,
                            "ts": time.time()}
            sc._save(P, sid, d)
            self.store.event(P.id, sid, "track_studio_batch_run", detail={
                "track": name, "sprint": sid, "covers": item.get("covers") or [sid],
                "request": item["req"]})
            sc._start(P, self.store.task(P.id, sid) or t, d["pending"])
            d = sc._d(P, sid)
            if d.get("run"):
                cur["run_id"] = d["run"].get("run_id")
                batch["current"] = cur
                self._batch_set(P, row, batch, merge_wait=None)
                return
            last = d.get("last") or {}
            if d.get("pending") or not last or last.get("run_id") == cur["before"]:
                why = (self.store.task(P.id, sid) or {}).get("next_action") or "Studio"
                self._wait(P, row, f"merge Studio batch: {sid} waits to start ({why})")
                return
            outcome = last                                # it could not start (ERROR)
        elif d.get("run") or d.get("pending"):
            outcome = sc.tick(P, self.store.task(P.id, sid) or t, None)
            if outcome is None:
                run = sc._d(P, sid).get("run") or {}
                if run.get("run_id") and cur.get("run_id") != run["run_id"]:
                    cur["run_id"] = run["run_id"]
                    batch["current"] = cur
                    self._batch_set(P, row, batch)
                self._batch_over_lease(P, row, batch)
                return
        else:
            last = d.get("last") or {}
            if last.get("run_id") and last.get("run_id") != cur.get("before"):
                outcome = last                            # consumed by another tick
            else:
                batch["current"] = None                   # lost: start it again
                self._batch_set(P, row, batch)
                return
        self._batch_record(P, self.store.track(P.id, name) or row, item, outcome or {})

    def _outputs_before(self, P, sid: str) -> dict:
        """{path: hash} of what lies uncommitted where a scripted run of `sid` writes, before
        it starts: until the run changes such a file it is not the run's (batch_files)."""
        pats = self._output_patterns(P, sid) + [f"docs/evidence/{sid}/**"]
        try:
            return {p: P.ws.file_hash(p) for _, p in P.ws.status() if matches_any(p, pats)}
        except Exception as e:                                    # noqa: BLE001
            self.c.log(f"{P.id}: merge Studio batch: files before {sid}'s run not read: {e}")
            return {}

    @staticmethod
    def _output_patterns(P, sid: str) -> list:
        from .. import studio_calls as SC
        return [str(x).replace("{task}", sid) for x in SC.settings(P).get("outputs") or []]

    def batch_files(self, P, tid: str, paths) -> set:
        """Those of `paths` that the Studio run of a track's merge batch is writing in P's
        checkout now (v0.181.415): the output files [studio_calls] names for its sprint and the
        pictures it logged, which the coordinator commits when the run ends (studio_calls._commit).
        They say nothing about sprint `tid`, which is checked in the same checkout. Empty in a
        track's own checkout, for the batch's own sprint, and as soon as the run has ended."""
        if self.tm.is_track(P) or not paths:
            return set()
        sc, out = self.c.studio_calls, set()
        for row in self.store.tracks(P.id):
            cur = ((row.get("data") or {}).get("studio_batch") or {}).get("current") or {}
            sid = str(cur.get("sprint") or "")
            run = (sc._d(P, sid).get("run") or {}) if sid and sid != tid else {}
            if not run or run.get("run_id") != cur.get("run_id"):
                continue
            pats, caps = self._output_patterns(P, sid), set(sc._run_captures(P, sid, run))
            before = cur.get("dirty") or {}
            out |= {p for p in paths if (matches_any(p, pats) or p in caps)
                    and not (p in before and P.ws.file_hash(p) == before[p])}
        return out

    def _batch_of_now(self, P, row: dict, batch: dict) -> dict:
        """The batch without the runs that main's code has left behind: a check that waited (for
        the owner, for Studio) gave main back, and what was committed since was not played."""
        cand = CD.of(row)
        try:                             # a candidate that waits is not in the checkout
            head = cand["tip"] if cand and CD.current(P) != cand["branch"] else P.ws.head()
        except Exception:                                        # noqa: BLE001 (looked at again)
            return batch
        res, old, seen = batch.get("results") or [], [], {head: False, "": False}
        for r in res:
            at = str(r.get("head") or "")
            if at not in seen:
                g = _git(P.profile.workspace, "diff", "--quiet", at, head, "--", ".",
                         ":(exclude)docs", check=False)
                seen[at] = g.returncode != 0             # git cannot say: run it again
            if seen[at]:
                old.append(r)
        if not old:
            return batch
        batch = {**batch, "results": [r for r in res if r not in old]}
        self._batch_set(P, row, batch)
        self.store.event(P.id, "", "track_studio_batch_again", detail={
            "track": row["name"], "head": head[:12], "sprints": [r["sprint"] for r in old]})
        return batch

    def _batch_over_lease(self, P, row: dict, batch: dict) -> None:
        """Never interrupted mid-run; an overrun of the lease bound is noted once."""
        if self.tm.resources.lease_over(P) and not batch.get("over_noted"):
            batch["over_noted"] = True
            self._batch_set(P, row, batch)
            self.store.event(P.id, "", "track_gate_over_lease", detail={
                "track": row["name"], "batch": True,
                "minutes": (self.tm.resources.lease(P) or {}).get("minutes")})

    def _batch_record(self, P, row: dict, item: dict, outcome: dict) -> None:
        name, sid = row["name"], item["sprint"]
        batch = dict((row.get("data") or {}).get("studio_batch") or {})
        res = str(outcome.get("result") or "ERROR").upper()
        if res not in ("PASS", "FAIL"):
            # a tooling fault (no verdict): retry this sprint later, the ones that passed
            # stay passed; after GATE_TOOLING_RETRIES the track fails as a tooling fault
            batch.update(current=None, leased=False)
            self._batch_set(P, row, batch)
            self.tm.resources.release_studio(P, name, "Studio batch tooling fault")
            self._tooling_fault(P, self.store.track(P.id, name) or row,
                                f"merge Studio batch: {sid} tooling error: "
                                f"{str(outcome.get('error') or 'no verdict')[:900]}",
                                stage="studio_batch")
            return
        failing = [f"row {f.get('row')} {f.get('verdict')}" for f in outcome.get("failures") or []]
        if res == "FAIL" and not failing:
            failing = ["the host half (tools/gate.ps1) did not pass"
                       if outcome.get("stage") == "host" else
                       (outcome.get("finish_line") or "gate FAIL")]
        covers = list(item.get("covers") or [sid])
        if item.get("key") == "regression":
            # the shared full regression counts for every suite-less sprint it covers
            sc = self.c.studio_calls
            for s in covers:
                if s == sid:
                    continue
                d = sc._d(P, s)
                d["last"] = {**{k: v for k, v in outcome.items() if k != "prompt"},
                             "track": name, "run_as": sid}
                sc._save(P, s, d)
        rec = {"sprint": sid, "key": item.get("key") or sid, "covers": covers,
               "result": res, "run_id": outcome.get("run_id"),
               "head": outcome.get("head"), "counts": outcome.get("counts") or {},
               "failures": failing[:20], "stage": outcome.get("stage"),
               "finish_line": outcome.get("finish_line") or "", "commit": outcome.get("commit"),
               **({"flips": [f["row"] for f in outcome["flips"]]} if outcome.get("flips") else {})}
        batch["results"] = list(batch.get("results") or []) + [rec]
        batch["current"] = None
        self._batch_set(P, row, batch, **({"batch_faults": None} if CD.of(row) else {}))
        self.store.event(P.id, sid, "track_studio_batch_result", detail={
            "track": name, **{k: v for k, v in rec.items() if k != "counts"}})
        self._batch_step(P, self.store.track(P.id, name))

    def _batch_end(self, P, row: dict, batch: dict) -> None:
        name = row["name"]
        results = list(batch.get("results") or [])
        red = [r for r in results if r.get("result") not in ("PASS", "SKIPPED")]
        self.tm.resources.release_studio(P, name, "Studio batch " + ("red" if red else "green"))
        batch.update(leased=False, current=None, finished=self.clock())
        gate = dict((row.get("data") or {}).get("gate") or {})
        gate.update(studio=True, studio_batch=[{k: r.get(k) for k in
                                                ("sprint", "key", "covers", "result", "run_id",
                                                 "failures") + (("flips",) if r.get("flips") else ())}
                                               for r in results])
        cand = CD.of(row)
        mine = [r for r in red if not self._owed(P, r)]
        if red and cand and not mine:
            # another sprint verifies these rows later: it needs the code on main
            if not CD.land(self, P, self.store.track(P.id, name)):
                return
            row, cand = self.store.track(P.id, name), {}
        if red:
            findings = [(f"{', '.join(r.get('covers') or [r['sprint']])} (full regression, run "
                         f"as {r['sprint']})" if r.get("key") == "regression" else r["sprint"])
                        + f" {r['result']}: " + "; ".join(r.get("failures") or [])
                        for r in red]
            gate.update(result=FAIL, findings=findings[:20])
            self._set(P, row, studio_batch=batch, gate=gate, merge_stage=None)
            self.store.event(P.id, "", "track_studio_batch_red", detail={
                "track": name, "sprints": sorted({c for r in red for c in r.get("covers") or [r["sprint"]]}),
                "on_main": not cand, "findings": findings[:10]})
            if cand and CD.reopen(self, P, self.store.track(P.id, name), mine):
                return
            repaired = [] if cand else self._repair_red(P, row, red)
            moved = ((self.store.track(P.id, name) or {}).get("data") or {}).get(
                "repair_on_slot") or {}
            where = (f"on {moved['slot']} (lane {moved['lane']})" if repaired and moved.get("lane")
                     else "on main")
            self.tm.fail(P, self.store.track(P.id, name),
                         "merge Studio batch red: " + " | ".join(findings[:4])
                         + (" (main does not have this code)" if cand else "")
                         + (f" (Lead repair {where}: {', '.join(repaired)})" if repaired else ""))
            return
        gate.update(result=PASS)
        self._set(P, row, studio_batch=batch, gate=gate, merge_stage="done")
        self.store.event(P.id, "", "track_studio_batch_green", detail={
            "track": name, "sprints": [r["sprint"] for r in results]})
        self._finish(P, self.store.track(P.id, name))

    def _owed(self, P, r: dict) -> bool:
        """Another sprint verifies this red one later (its plan says so)."""
        fn = getattr(P.adapter, "verification_owner", None)
        try:
            return callable(fn) and bool(fn(str(r.get("sprint") or "")))
        except Exception:                                         # noqa: BLE001
            return False

    def _repair_red(self, P, row: dict, red: list) -> list:
        """2026-10-30 (Victor: "Build Lead repair"): a red merge Studio batch left GF-RT1..3
        COMPLETE with their code already on master and nothing to fix them; the track just
        failed. The Lead reopens each red sprint on the main checkout (Studio is there) with
        the failing rows as its assignment, in batch order, each after the previous one it
        depends on. A sprint whose plan says another sprint verifies it (MV2-7 -> MV2-V1) is
        owed there instead. Returns the reopened ids ([] = off or nothing to repair)."""
        lead = getattr(self.c, "lead", None)
        if not self.tm.setting(P, "merge_red_repair") or lead is None or not lead.enabled(P):
            return []
        owner_fn = getattr(P.adapter, "verification_owner", None)
        name = row["name"]
        out: list = []
        owed: dict = {}
        for r in red:
            sid = str(r.get("sprint") or "")
            t = self.store.task(P.id, sid) if sid else None
            if t is None or t["state"] != S.COMPLETE:
                continue
            owner = ""
            if callable(owner_fn):
                try:
                    owner = str(owner_fn(sid) or "")
                except Exception:                                 # noqa: BLE001
                    owner = ""
            if owner:
                owed[sid] = owner
                continue
            rows = "; ".join(str(x) for x in (r.get("failures") or [])[:12]) or r.get("result")
            assignment = (
                f"Lead repair (track {name} merge): {sid}'s code is already on the main branch, "
                f"but the merge's scripted Studio gate was {r.get('result')} for it at "
                f"{str(r.get('head') or '')[:12]}: {rows}. Read the gate's lines file and "
                f"evidence log for the failing rows, find why each one fails in Studio (a check "
                f"that never set up what it tests, e.g. a feature flag the plan says is on in "
                f"the test only, or a code bug), fix it within the sprint's file list, request "
                f"the scripted Studio gate, and report DONE when it is green. Do not weaken an "
                f"assertion or pin a red baseline to make a row pass.")
            deps = [d for d in out if d in self._plan_deps(P, sid)]
            try:
                self.c.repair_reopen(P.id, sid, deps, "lead_manager",
                                     f"track {name} merge Studio batch", assignment)
            except Exception as e:                                # noqa: BLE001
                self.store.event(P.id, sid, "warning", detail={
                    "merge_repair": f"{type(e).__name__}: {e}"[:300], "track": name})
                continue
            out.append(sid)
        # what this track waits for now (tracks/settle.py)
        self.store.merge_track_data(P.id, name, red_repair={"reopened": out, "owed": owed})
        slot = self._repair_to_slot(P, row, out) if out else {}
        self.store.event(P.id, "", "track_studio_repair", detail={
            "track": name, "reopened": out, "owed": owed, **slot})
        return out

    def _repair_to_slot(self, P, row: dict, sids: list) -> dict:
        """[automation] merge_red_repair_slot (NATIVE_OPERATOR_HELPERS 4): the reopened sprints
        go on one repair lane `<lane>r` bound to a free slot (the failed lane's own slot first,
        its Studio place copy is warm), instead of waiting on the main queue behind the running
        main sprint (2026-11-28 TOUR-1a: the operator ran `tracks start --slot` by hand, lane
        tour1ar). They stay on the main line, as before, when the switch is off, a sprint is
        workstation-only, no slot or agent seat is free, or a plan shares a file with other
        open work. {"repair_lane", "repair_slot"} or {"repair_slot_why"}."""
        from .. import slotfill
        from ..board import _workstation_only
        if not self.tm.setting(P, "merge_red_repair_slot"):
            return {}
        name = row["name"]

        def stay(why: str) -> dict:
            return {"repair_slot_why": why[:300]}
        own = str((row.get("data") or {}).get("slot") or "")
        ws = [s for s in sids if _workstation_only(P, s)]
        if ws:
            return stay(f"{', '.join(ws)} workstation-only")
        tm = self.tm
        if tm.agents_running() >= tm.max_agents():
            return stay(f"max_agents {tm.max_agents()} is in use")
        free = slotfill.free_slots(self.c, P)
        others = {str((r.get("data") or {}).get("slot") or "") for r in self.store.tracks(P.id)
                  if r["name"] != name and r["state"] in ("planned", "running", "merging")}
        if own and own not in others and own not in free:
            free = [own] + free                    # held only by the lane that is failing now
        if not free:
            return stay("no slot is free")
        slot = own if own and own in free else free[0]
        try:
            an = tm.analyze(P)
            open_ids = [t["task_id"] for t in self.store.tasks(P.id)
                        if t["state"] not in S.TERMINAL and t["task_id"] not in sids]
            for sid in sids:
                clash = slotfill._clash(an, sid, open_ids)
                if clash:
                    return stay(clash if clash.startswith(sid) else f"{sid} {clash}")
        except Exception as e:                                    # noqa: BLE001
            return stay(f"the plans could not be read: {type(e).__name__}: {e}")
        base, lane, n = f"{name}r"[:40], f"{name}r"[:40], 1
        while self.store.track(P.id, lane):
            n += 1
            lane = f"{base[:36]}-{n}"
        try:
            tm.create(P, lane, list(sids), None, "merge_repair", slot=slot)
            tm.start(P, lane, "merge_repair")
        except Exception as e:                                    # noqa: BLE001
            left = self.store.track(P.id, lane)
            if left and left["state"] == "planned":
                try:
                    tm.stop(P, lane, "merge_repair", "could not start")
                except Exception:                                 # noqa: BLE001
                    pass
            return stay(f"the repair lane did not start: {type(e).__name__}: {e}")
        self._set(P, row, repair_on_slot={"lane": lane, "slot": slot, "sprints": list(sids)})
        self.store.event(P.id, "", "merge_repair_on_slot", detail={
            "track": name, "lane": lane, "slot": slot, "sprints": list(sids), "digest": True,
            "text": f"lane {name}'s red merge Studio batch: the Lead repair of "
                    f"{', '.join(sids)} runs on {slot} (lane {lane}), not behind the main line"})
        return {"repair_lane": lane, "repair_slot": slot}

    def _plan_deps(self, P, sid: str) -> list:
        try:
            return list(P.adapter.describe(sid).deps or [])
        except Exception:                                         # noqa: BLE001
            return []

    # ------------------------------------------------------------------ background / retries

    def _bg_verify(self, P, row: dict, spec, head: str, base: str) -> tuple:
        """The adapter's verify of the merged head as a bg_checks job (kind "merge"):
        ("done", rows | exception) once finished, else (state, value) while it runs or
        waits for a slot; a note (merge_wait) says so and `merge_bg` holds main
        sessions (checks_busy)."""
        try:
            cap = int(self.tm.setting(P, "max_parallel_checks") or 2)
            wait = float(self.tm.setting(P, "inline_check_wait_s") or 0)
        except (KeyError, TypeError, ValueError):
            cap, wait = 2, 2.0
        name = row["name"]
        key = (P.id, f"track:{name}", "merge", head)
        if not (row.get("data") or {}).get("merge_bg"):
            self._set(P, row, merge_bg={"head": head, "since": self.clock()})
        st, val = self.c.bg_checks.run(
            key, lambda: list(P.adapter.verify(spec, "verify", head, base)), wait, cap)
        if st == "done":
            self._set(P, row, merge_bg=None, merge_wait=None)
            return st, val
        self._wait(P, self.store.track(P.id, name) or row,
                   f"merge gate checks {'queued' if st == 'queued' else 'running'} in the "
                   f"background at {head[:12]}")
        return st, val

    def candidate_on(self, P) -> str:
        """The track whose merged code the main checkout holds instead of main ('' = none)."""
        return CD.testing(P) or next((r["name"] for r in self.store.tracks(P.id)
                                      if CD.of(r) and CD.using(r)), "")

    def checks_busy(self, P, but: str = "") -> str:
        """The track whose merge gate runs on P's main checkout now ('' = none): main stays
        where it is until it ended (v0.181.372: a gate in Studio too). Main sessions and repo
        changes wait for it. The coordinator's own commits of docs (memory, plan, progress) do
        not: no gate reads them, and the runner allows them."""
        try:
            P = self.tm.main_of(P)
            if CD.testing(P) not in ("", but):
                return CD.testing(P)
            for r in self.store.tracks(P.id):
                if r["name"] != but and (CD.using(r) or (r["data"] or {}).get("landing")):
                    return r["name"]          # its scripted Studio runs need HEAD to stay put
        except Exception:                                         # noqa: BLE001
            return ""
        return ""

    def keeps_check(self, key: tuple) -> bool:
        """bg_checks sweep: a "merge" job lives while its track still merges at the gate."""
        tid = str(key[1])
        if not tid.startswith("track:"):
            return False
        r = self.store.track(key[0], tid[len("track:"):])
        return bool(r and r["state"] == "merging"
                    and (r.get("data") or {}).get("merge_stage") == "gate")

    def _tooling_fault(self, P, row: dict, why: str, run: Optional[dict] = None,
                       stage: str = "gate") -> None:
        """D: a merge gate that failed on tooling, not on the code: clear a stale runner
        lock and retry the gate (GATE_TOOLING_RETRIES times, backoff doubling) before
        the track fails."""
        from ..autoheal import OWNER_FIX, OWNER_RECHECK_S, infra_signature
        from ..studio_calls import owner_uncommitted, uncommitted_paths
        data = row.get("data") or {}
        n = int(data.get("gate_retries") or 0)
        paths = uncommitted_paths(why)
        if paths:                            # main's working tree: never the track's own files
            why = owner_uncommitted(paths)
        sig = infra_signature(why)
        if sig == "wrong_place" or sig in OWNER_FIX:
            # v0.181.367: the owner opens the TEST place; the track waits with its work, and
            # no retry is counted. v0.181.370: the same for main's own files and a Studio edit
            # known by all of its words: the files stand at the end, and another file is news
            told = why[:150] + "|" + hashlib.sha256(why.encode("utf-8", "replace")).hexdigest()[:12]
            self._set(P, row, merge_stage=stage, merge_bg=None, gate_wait=sig,
                      gate_told=told, gate_retry_at=self.clock() + OWNER_RECHECK_S,
                      gate_last_fault=why[:400])
            if data.get("gate_told") != told:
                # track names are used again: an earlier track's alert does not count for this one
                self.store.set_meta(f"owner_notice:{P.id}:track:{row['name']}:{sig}", "")
            self.c._owner_notice(
                P, f"track:{row['name']}", sig, why,
                f"{P.id}: track {row['name']} waits for " + (
                    "the TEST place" if sig == "wrong_place" else "you: its merge gate cannot run"),
                f"{why[:600]} The track is done and waits to merge; its gate is tried again "
                f"every {OWNER_RECHECK_S // 60} min.", told=told)
            return
        if n >= GATE_TOOLING_RETRIES:
            self._set(P, row, merge_stage=None, merge_bg=None, gate_retry_at=None)
            self.tm.fail(P, self.store.track(P.id, row["name"]) or row,
                         f"{why} (after {n} retr{'y' if n == 1 else 'ies'})")
            return
        cleared = self._clear_runner_lock(P, run)
        delay = GATE_RETRY_BACKOFF_S * (2 ** n)
        reloaded = sync_note = ""
        if "live=missing" in why and "UNRESOLVED" in why:
            from foundry_automation.studio_sync import mode_of
            sync = mode_of(P.profile)
            if sync == "rojo":
                # 2026-10-30 track pt: the merge added PT_1_check.lua and its mount; the
                # running Rojo never re-reads its project file, so Studio lacked it and both
                # retries failed the same way. Restart Rojo, reopen the place, then retry.
                reloaded = self._reload_studio(P, row)
                delay = max(delay, ROJO_RELOAD_WAIT_S)
            elif sync == "mcp_push":
                # v0.181.299: no Rojo to restart. The retried gate pushes HEAD again, reading
                # the merged default.project.json (new mounts included); no reopen needed
                sync_note = ("repush: studio_sync = mcp_push, the retried gate pushes HEAD "
                             "(with the merged project file's new mounts) before its verify")
            else:
                sync_note = ("not reloaded: studio_sync = manual, Studio holds only what an "
                             "implementer copied; the new files must be copied into Studio "
                             "before the retry can pass")
        self._set(P, row, merge_stage=stage, merge_bg=None, gate_retries=n + 1,
                  gate_retry_at=self.clock() + delay, gate_last_fault=why[:400],
                  **({"batch_faults": n + 1} if stage == "studio_batch" and CD.of(row) else {}))
        self.store.event(P.id, "", "track_gate_retry", detail={
            "track": row["name"], "retry": n + 1, "of": GATE_TOOLING_RETRIES,
            "in_s": delay, "why": why[:400], "runner_lock_cleared": cleared,
            "studio_reload": reloaded, **({"studio_sync": sync_note} if sync_note else {})})

    def _reload_studio(self, P, row: dict) -> str:
        """Restart Rojo and ask the client to reopen the TEST place ('' on success, else
        why not). Never raises."""
        try:
            from .. import client_api
            why = client_api.restart_component("rojo")
            if why:
                return f"rojo restart: {why}"
            sprints = list(row.get("sprints") or [])
            job = client_api.studio_reopen(sprints[0] if sprints else row["name"])
            return "" if job and job.get("job") else "studio reopen: no job"
        except Exception as e:                                    # noqa: BLE001
            return f"{type(e).__name__}: {e}"[:200]

    def _clear_runner_lock(self, P, run: Optional[dict]) -> bool:
        """Remove the studio_gate runner lock (<main>/.plan/tmp/gate/runner.lock) when
        it names the ended run's pid or a dead process. True when removed."""
        import json
        from ..fast_lane import GATE_DIR
        p = os.path.join(P.profile.workspace, *GATE_DIR.split("/"), "runner.lock")
        try:
            with open(p, encoding="utf-8") as f:
                cur = json.load(f)
        except (OSError, ValueError):
            return False
        pid = cur.get("pid") if isinstance(cur, dict) else None
        ours = bool(run and run.get("pid") and pid == run.get("pid"))
        if not ours and pid and self._pid_alive(int(pid)):
            return False
        try:
            os.remove(p)
            return True
        except OSError:
            return False

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        try:
            from ..autoheal import pid_alive
            return bool(pid_alive(pid))
        except Exception:                                         # noqa: BLE001
            return False

    # ------------------------------------------------------------------ done

    def _finish(self, P, row: dict) -> None:
        from .. import checks_done
        if checks_done.merge_holds(self, P, row):        # agreed checks left to the merge's Studio run
            return
        self.tm.resources.release_studio(P, row["name"], "merged")
        if not CD.land(self, P, row):
            return
        row = self.store.track(P.id, row["name"]) or row
        data = row.get("data") or {}
        head = data.get("merge_head") or P.ws.head()
        data = {k: v for k, v in data.items() if k not in ("merge_bg", "gate_retry_at")}
        self.tm.resources.release_for_track(P, row["name"])
        removed = False if plain.on(P) else self.tm.remove_worktree(P, row, "merged")
        self.store.update_track(P.id, row["name"], state="merged", merged_sha=head,
                                data={**data, "merge_stage": "merged", "merge_wait": None,
                                      "worktree_removed": removed, "merged_ts": self.clock(),
                                      **plain.after(P, head)})
        self.store.event(P.id, "", "track_merged", detail={
            "track": row["name"], "head": head[:12], "base": str(data.get("merge_base") or "")[:12],
            "files": len(data.get("merged_files") or []), "sprints": row["sprints"],
            "gate": (data.get("gate") or {}).get("result"), "worktree_removed": removed})
        if plain.on(P):
            self.tm.forget_project(P, row["name"])
            plain.tick(self.c, P)
