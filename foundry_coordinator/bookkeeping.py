"""Deterministic bookkeeping the coordinator does itself, never a model session
(automation revamp B1/B4/B7, 2026-10-21).

UI-D1 and UI-02a spent ~20 implementer sessions on work with no product content:
committing the gate's captures and evidence log, ticking plan checklists, writing
closeout documents. Here the coordinator makes those commits itself and records
their SHAs in the task data (`coord_commits`), so its own checks can tell its
commits from the agent's: a hygiene or scope check fails a session only for a
file the agent changed. The SHA list is the authority, not the commit message,
which an agent could copy.
"""

from __future__ import annotations

import collections
import json
import re
from typing import Optional

from .adapters.git import GitError, Workspace, git_env, parse_named
from .profile import matches_any

KEY = "coord_commits"            # task data: SHAs of commits the coordinator made
OWNER_KEY = "owner_commits"      # task data: SHAs of commits made by hand while the sprint waited for the owner
MAX_KEPT = 200


def message(P, tid: str, text: str) -> str:
    """`text` under the profile's commit prefix ("T1" -> "T1: text")."""
    prefix = str(P.profile.commit.get("prefix", "{task}") or "{task}").replace("{task}", tid)
    head = prefix.rstrip()
    if not head.endswith(":"):
        head += ":"
    return f"{head} {text}"


def commits(t: dict) -> set:
    return set((t.get("data") or {}).get(KEY) or [])


def by_hand(t: dict) -> set:
    """The commits made by hand at a stop for the owner, outside the sprint's files (checks_done.after_stop)."""
    return set((t.get("data") or {}).get(OWNER_KEY) or [])


def commit_env(P, paths: list) -> Optional[dict]:
    """The project's environment for a coordinator commit of exactly `paths`
    (adapter.commit_env: AU_ALLOW_SCOPE for AU's hooks); None when it gives none."""
    fn = getattr(getattr(P, "adapter", None), "commit_env", None)
    if not callable(fn):
        return None
    try:
        env = fn(sorted(str(p) for p in paths))
    except Exception:                                             # noqa: BLE001
        return None
    return dict(env) if isinstance(env, dict) and env else None


def commit(c, P, t: dict, paths: list, text: str, kind: str) -> tuple[str, str]:
    """Commit exactly `paths` in the workspace as the coordinator. (sha, "") on a
    commit, ("", "") when there was nothing to commit, ("", error) on failure (the
    paths are unstaged again by commit_paths)."""
    tid = t["task_id"]
    msg = message(P, tid, text)
    try:
        sha = P.ws.commit_paths(sorted(paths), msg, env=commit_env(P, paths))
    except (GitError, OSError) as e:
        c.store.event(P.id, tid, "coordinator_commit_failed", detail={
            "kind": kind, "paths": sorted(paths)[:40], "error": str(e)[:400]})
        return "", str(e)[:400]
    if not sha:
        return "", ""
    cur = c.store.task(P.id, tid) or t
    kept = list((cur.get("data") or {}).get(KEY) or []) + [sha]
    c.store.merge_data(P.id, tid, **{KEY: kept[-MAX_KEPT:]})
    c.store.event(P.id, tid, "coordinator_commit", detail={
        "kind": kind, "sha": sha, "message": msg, "paths": sorted(paths)[:40],
        "count": len(paths)})
    return sha, ""


# a sprint id: capitalised, with a digit somewhere (UI-SKIN2, AS-V01, GF-GATE1, S57a, S24)
_PREFIX = re.compile(r"^([A-Z][A-Za-z0-9]*(?:-[A-Za-z0-9.]+)*):")


# 2026-11-09 VR-MAP2: a digit-less id in capitals with a hyphen is a sprint too (VR-AS-SYNC,
# VQ-SYNC); its commits were blamed on VR-MAP2 and the scope check repeated three times
_CAPS_ID = re.compile(r"^[A-Z]{2,}(?:-[A-Z0-9]{2,})+$")


def _is_sprint_id(x: str) -> bool:
    return any(ch.isdigit() for ch in x) or bool(_CAPS_ID.match(x))


def other_sprint(subject: str, tid: str) -> bool:
    """A commit subject that starts with ANOTHER sprint's id prefix ("UI-SKIN2: ...") is
    that sprint's work. 2026-10-28 AS-P5: master moved under a long sprint (UI-SKIN2
    captures, coordinator commits for AS-V0x / AS-D13 docs); its scope check blamed it for
    them, it asked for scope grants on other sprints' files, and each grant restarted it."""
    owner = sprint_owner(subject)
    return bool(owner) and owner != tid


def sprint_owner(subject: str) -> str:
    """The sprint a commit subject belongs to: its id prefix, or the INNER one of a double
    prefix ("UI-SKIN2: AS-P5: ..." is AS-P5's: 2026-10-29 UI-SKIN2's verification reworded
    AS-P5's commits before v0.157.19, and those subjects stay in history). '' = none."""
    s = str(subject or "")
    owner = ""
    for _ in range(3):
        m = _PREFIX.match(s)
        if not m or not _is_sprint_id(m.group(1)):
            break
        owner = m.group(1)
        s = s[m.end():].lstrip()
    return owner


def prep_commit(subject: str, prep: tuple = ()) -> bool:
    """A commit whose subject starts with a prep-queue entry's message is the operator's
    prep landing (or a cherry-pick of its branch), never a session's change.
    2026-10-29 MV2-0: the TIER-C prep was cherry-picked into its range; scope blamed it."""
    s = str(subject or "")
    return any(m and s.startswith(m) for m in prep)


# ---- whose commit is it (v0.181.368) ------------------------------------------------------
# A subject's sprint id, a trailer and a prep entry's message are CLAIMS: whoever writes the
# commit writes them, and a session writes its own. What decides is the coordinator's record of
# HEAD at each session's start and end:
#   * a commit from before this task's first session: a claim is believed;
#   * one that appeared while its own session had the checkout: only a record speaks for it, its
#     SHA on the coordinator's list, a landed prep entry, a track that landed on main, or another
#     sprint's session whose start and end are both known and which holds the commit;
#   * one from between its sessions: the same, and on the main checkout also the owner's chat
#     (a trailer without a sprint id), a prep message, and the claimed sprint's own sessions;
#   * one that was on main before a merge brought it into the track its session worked in is
#     main's, unless it changes a file of this sprint's own list (v0.181.426).
# What the records cannot say never counts for the claim.

START_KEYS = ("prompt_head", "head_start")       # session data: HEAD when it started
END_KEY = "end_head"                             # ... and when it ended ("" = git could not say)
WHERE_KEY = "prompt_track"                       # ... and the track whose worktree it had ("" = main)
_SHA = re.compile(r"^[0-9a-f]{40}$")
_LOGS: "collections.OrderedDict" = collections.OrderedDict()      # what git said of a fixed range
MAX_LOGS = 24
_HISTORY: "collections.OrderedDict" = collections.OrderedDict()   # (path, base, head): (parents, closures)


def _mapped(t: dict, sha: str) -> str:
    """`sha`, or what it became when the coordinator reworded commits (commits.py)."""
    m = (t.get("data") or {}).get("commit_map") or {}
    for _ in range(10):
        new = m.get(str(sha or "")[:12])
        if not new or new == sha:
            break
        sha = new
    return str(sha or "")


def _once(P, base: str, head: str, what: str, fn):
    """fn() for a range of two full SHAs once: it cannot change, and one check asks many times."""
    if not (_SHA.match(str(base)) and _SHA.match(str(head))):
        return fn()
    key = (type(P.ws).__name__, str(getattr(P.ws, "path", "")), base, head, what)
    if key not in _LOGS:
        _LOGS[key] = fn()
        while len(_LOGS) > MAX_LOGS:
            _LOGS.popitem(last=False)
    else:
        _LOGS.move_to_end(key)
    return _LOGS[key]


class _Range:
    """The commits of base..head, and what the session records say about them."""

    def __init__(self, store, P, t: dict, base: str, head: str):
        self.store, self.P, self.t, self.head = store, P, t, head
        self.tid = str(t.get("task_id") or "")
        self.track = str(getattr(P.profile, "__dict__", {}).get("track") or "")
        self.base = base
        self.parents: dict = {}
        self.when: dict = {}
        text = _once(P, base, head, "graph", lambda: P.ws.run(
            "log", "--format=%H %ct %P", f"{base}..{head}", "--"))
        for line in text.splitlines():
            parts = line.split()
            if len(parts) >= 2:
                self.parents[parts[0]] = parts[2:]
                self.when[parts[0]] = float(parts[1])
        self._anc = _once(P, base, head, "ancestors", dict)
        self._windows: dict = {}
        self._came: dict = {}

    def _history(self) -> Optional[tuple]:
        """({commit: its parents}, {commit: everything it was made on}, commits git does not have):
        the history of base and head, read once, and what _know added."""
        if not (_SHA.match(str(self.base)) and _SHA.match(str(self.head))):
            return None
        key = (str(getattr(self.P.ws, "path", "")), self.base, self.head)
        if key not in _HISTORY:
            _HISTORY[key] = (self._read_history(self.head, self.base), {}, set())
            while len(_HISTORY) > 2:
                _HISTORY.popitem(last=False)
        return _HISTORY[key]

    def _read_history(self, *args: str) -> dict:
        text = self.P.ws.run("rev-list", "--parents", "--ignore-missing", *args, "--")
        return {x: ps for x, *ps in (line.split() for line in text.splitlines() if line)}

    def _know(self, points) -> None:
        """Reads the history of `points` too, all in one call: where sessions began and ended."""
        try:
            got = self._history()
            if got is None:
                return
            up, _seen, gone = got
            new = sorted({p for p in points if _SHA.match(str(p or "")) and p not in up and p not in gone})
            for i in range(0, len(new), 400):
                part = new[i:i + 400]
                up.update(self._read_history(*part, f"^{self.head}", f"^{self.base}"))
                gone.update(p for p in part if p not in up)
        except Exception:                                         # noqa: BLE001
            pass                                                  # git is asked for each pair

    def _older_than(self, b: str) -> Optional[set]:
        """Everything `b` was made on, itself included; None when it cannot be read."""
        self._know([b])
        try:
            got = self._history()
        except Exception:                                         # noqa: BLE001
            return None
        if got is None or (b not in got[0] and b not in got[2]):
            return None
        up, seen, gone = got
        if b in gone:
            return set()
        if b not in seen:
            found, todo = set(), [b]
            while todo:
                x = todo.pop()
                if x not in found:
                    found.add(x)
                    todo.extend(up.get(x) or ())
            if len(seen) >= 12:                                  # each may hold the whole history
                seen.clear()
            seen[b] = found
        return seen[b]

    def is_anc(self, a: str, b: str) -> bool:
        if not a or not b:
            return False
        if (a, b) not in self._anc and _SHA.match(str(a)):
            older = self._older_than(b)
            if older is not None:
                self._anc[(a, b)] = a in older
        if (a, b) not in self._anc:
            try:
                self._anc[(a, b)] = bool(self.P.ws.is_ancestor(a, b))
            except (GitError, OSError):
                return False
        return self._anc[(a, b)]

    def closure(self, sha: str) -> set:
        seen, todo = set(), [sha]
        while todo:
            x = todo.pop()
            if x in self.parents and x not in seen:
                seen.add(x)
                todo.extend(self.parents[x])
        return seen

    def _met(self, a: str, b: str) -> set:
        """The commits of this range that `a` and `b` have in common."""
        x, y = self._older_than(a), self._older_than(b)
        if x is not None and y is not None:
            return {c for c in self.parents if c in x and c in y}
        try:
            rc, out, _ = self.P.ws._proc(["merge-base", a, b], timeout=60, env=git_env())
        except Exception:                                         # noqa: BLE001
            return set()
        return self.closure(out.strip()) if rc == 0 else set()

    def _before(self, start: str, end: str) -> set:
        """The commits that were there when a session began at `start`. A session that rewrote
        history began at a commit this range does not hold: up to where the two still met."""
        if start in self.parents:
            return self.closure(start)
        if start and not self.is_anc(start, self.base):
            return self._met(start, end)
        return set()

    def chain(self, end: str, start: str = "") -> set:
        """The commits a session in one checkout can have made between two points: from `end`
        back by first parents. What a merge brought in is not among them."""
        out: set = set()
        while end in self.parents and end != start and end not in out:
            out.add(end)
            end = (self.parents[end] or [""])[0]
        return out

    def _sessions(self, t: dict) -> list:
        """The task's sessions that may write the checkout, oldest first: the implementer's, and
        the Lead's with write access (only those have a start on record)."""
        rows = [s for s in self.store.sessions(self.P.id, str(t.get("task_id") or ""))
                if s.get("role") == "implementer"
                or (s.get("role") == "lead" and self._start(s))]
        self._know(_mapped(t, x) for s in rows for x in (
            self._start(s), str((s.get("data") or {}).get(END_KEY) or "")))
        return sorted(rows, key=lambda s: float(s.get("created_ts") or 0))

    def _times(self, s: dict) -> set:
        lo = float(s.get("created_ts") or 0) - 5
        hi = float(s.get("ended_ts") or 0) + 5
        return {x for x, ts in self.when.items() if lo <= ts <= hi}

    @staticmethod
    def _start(s: dict) -> str:
        data = s.get("data") or {}
        return next((str(data[k]) for k in START_KEYS if data.get(k)), "")

    def held(self, t: dict) -> set:
        """The commits `t`'s sessions surely made: start and end known, the end in this range. A
        session that still runs in this checkout has everything since its start. One in another
        checkout has only what it committed there itself, not what it merged in, and nothing a
        session of the judged task committed here."""
        out: set = set()
        for s in self._sessions(t):
            data = s.get("data") or {}
            start = _mapped(t, self._start(s))
            here = WHERE_KEY in data and str(data.get(WHERE_KEY) or "") == self.track
            if s.get("ended_ts"):
                end = _mapped(t, str(data.get(END_KEY) or ""))
                here = here or WHERE_KEY not in data        # recorded before v0.181.368
            else:
                end = self.head if here else ""
            if start and end in self.parents and (start in self.parents
                                                  or self.is_anc(start, self.base)):
                if here:
                    out |= self.closure(end) - self.closure(start)
                else:
                    out |= self.chain(end, start) - (self.chain(self.head) & self.window(self.t))
        return out

    def _older(self, t: dict) -> set:
        """The commits made during `t`'s sessions of a coordinator before v0.181.368, which kept
        no record of where a session ended: by the times."""
        out: set = set()
        for s in self._sessions(t):
            if s.get("ended_ts") and END_KEY not in (s.get("data") or {}):
                out |= self._times(s)
        return out

    def window(self, t: dict, role: str = "") -> set:
        """The commits that may be `t`'s sessions' own (only those of `role` when given). What a
        record leaves open counts."""
        key = (str(t.get("task_id") or ""), role)
        if key in self._windows:
            return self._windows[key]
        out: set = set()
        rows = self._sessions(t)
        for i, s in enumerate(rows):
            if role and s.get("role") != role:
                continue
            data = s.get("data") or {}
            start, ended = _mapped(t, self._start(s)), s.get("ended_ts")
            # a session of a coordinator before v0.181.368, or one whose start git could not say
            if ended and (not start or END_KEY not in data):
                out |= self._times(s)
                continue
            end = _mapped(t, str(data.get(END_KEY) or "")) if ended else self.head
            if start != self.head and start not in self.parents and self.is_anc(self.head, start):
                continue                               # it began after this range
            if end not in self.parents:
                if end and end != self.head and self.is_anc(end, self.base):
                    continue                           # it ended before this range
                if str(data.get(WHERE_KEY) or "") != self.track and WHERE_KEY in data:
                    # another worktree: its commits came here by a landing, which is on record
                    continue
                if end:
                    # rewritten since (a track rebased for its merge, a session that took its
                    # own commits back): by the commits' own times, and what is left of it
                    out |= self._times(s) | (self._met(end, self.head)
                                             - self._before(start, self.head))
                    continue
                # git could not say where it ended: before its next session's start at the latest
                later = [_mapped(t, self._start(x)) for x in rows[i + 1:]]
                end = next((x for x in later if x in self.parents), self.head)
            made = self.closure(end) - self._before(start, end)
            out |= made - (self.came_in(str(data.get(WHERE_KEY) or "")) if made else set())
        self._windows[key] = out
        return out

    def came_in(self, where: str) -> set:
        """The commits a merge brought into track `where` that were on main before: what main
        held when the track landed, and for the track being judged what it holds now. Without
        what the track itself landed, and without one that changes a file of this sprint's own
        list. Nothing where the records or git cannot say."""
        if not where:
            return set()
        if where not in self._came:
            try:
                self._came[where] = self._not_its_files(self._from_main(where))
            except Exception:                                     # noqa: BLE001
                self._came[where] = set()
        return self._came[where]

    def _from_main(self, where: str) -> set:
        row = next((x for x in self.store.tracks(self.P.id) if x.get("name") == where), None) or {}
        spans = [(str(a), str(b)) for a, b in (row.get("data") or {}).get("ff_spans") or []]
        out: set = set()
        for a, b in spans:
            out |= self.closure(a) - self.chain(b)
        if where == self.track:
            main = str(getattr(self.P.profile, "__dict__", {}).get("main_workspace") or "")
            if main:
                out |= self._met(Workspace(main).head(), self.head) - self.chain(self.head)
        for a, b in spans:
            out -= self.closure(b) - self.closure(a)
        return out

    def _not_its_files(self, shas: set) -> set:
        """`shas` without the commits that change a file of the judged sprint's own list. A file it
        got by a grant after such a commit was made was not its own then: the allow-list grants a
        file because somebody's commit changed it, and that commit then looked like the sprint's."""
        if not shas:
            return shas
        scope = list(self.P.adapter.describe(self.tid).scope)
        data = self.t.get("data") or {}
        start = data.get("scope_start")
        start = set(start) if isinstance(start, list) else set()
        # a grant without a commit found the line there already: it says nothing about when
        got = {str(g.get("path")): float(g.get("ts") or 0) for g in reversed(data.get("scope_grants") or [])
               if isinstance(g, dict) and g.get("commit") and g.get("commit") != "recorded"}
        def own(sha: str) -> list:
            return [s for s in scope if s in start or got.get(s, 0) <= self.when.get(sha, 0)]
        files = dict(_once(self.P, self.base, self.head, "files", lambda: [
            (sha, tuple(fs)) for sha, fs in self.P.ws.commit_files(self.base, self.head)]))
        return {x for x in shas if x in files
                and not any(matches_any(f.replace("\\", "/"), own(x)) for f in files[x])}

    def before_first(self, t: dict) -> set:
        """The commits that were there before `t`'s first session: it had no process yet."""
        rows = self._sessions(t)
        if not rows:
            return set(self.parents)
        start = _mapped(t, self._start(rows[0]))
        if start in self.parents:
            return self.closure(start)
        if start:
            return set()
        lo = float(rows[0].get("created_ts") or 0) - 5
        return {x for x, ts in self.when.items() if ts < lo}

    def spoken_for(self) -> set:
        """The commits a record of the coordinator's gives to someone else."""
        return recorded(self.store, self.P) | self._landed() | cleared(self.store, self.P, self.t) | by_hand(self.t)

    def foreign(self, claimed: dict) -> set:
        """The commits of `claimed` ({sha: the sprint id it names, or ''}) that are not `t`'s."""
        if not claimed:
            return set()
        ok = self.spoken_for()
        inside, early = self.window(self.t), self.before_first(self.t)
        came = set().union(*(self.came_in(w) for w in {
            str((s.get("data") or {}).get(WHERE_KEY) or "") for s in self._sessions(self.t)}))
        out: set = set()
        others: dict = {}
        for sha, owner in claimed.items():
            if sha in ok or (sha in early | came and sha not in inside):
                out.add(sha)
                continue
            if owner and owner != self.tid and owner not in others:
                other = self.store.task(self.P.id, owner)
                others[owner] = (self.held(other), self._older(other)) if other else (set(), set())
            held, older = others.get(owner) or (set(), set())
            if sha in held:
                out.add(sha)
            elif sha in inside or self.track:
                continue                                # on a track only a record counts
            elif not owner or sha in older:
                out.add(sha)
        return out

    def _landed(self) -> set:
        """The commits of every track's steps into main (tracks/merge.py records each step)."""
        out: set = set()
        try:
            rows = self.store.tracks(self.P.id)
        except Exception:                                         # noqa: BLE001
            return out                                  # a store without tracks
        for row in rows:
            if row.get("name") == self.track:
                continue                                # its own work is what is being judged
            for a, b in (row.get("data") or {}).get("ff_spans") or []:
                if b in self.parents:
                    out |= self.closure(b) - self.closure(a)
        return out


def recorded(store, P) -> set:
    """Every commit the coordinator itself recorded in this project: its own ones for any task
    (merges of tracks into main included) and the landed prep entries. A task keeps its last
    MAX_KEPT; the events have them all (v0.181.426)."""
    out: set = set()
    for x in store.tasks(P.id):
        out |= commits(x)
    try:
        for r in store.q("SELECT detail FROM events WHERE project_id=? AND "
                         "kind='coordinator_commit'", (P.id,)):
            try:
                sha = json.loads(r["detail"] or "{}").get("sha")
            except (TypeError, ValueError, AttributeError):
                continue
            if sha:
                out.add(str(sha))
    except Exception:                                             # noqa: BLE001
        pass                                            # a store without events
    try:
        out |= {r["sha"] for r in store.q("SELECT sha FROM prep_queue WHERE project_id=? AND "
                                          "status='landed' AND sha<>''", (P.id,))}
    except Exception:                                             # noqa: BLE001
        pass                                            # a store without a prep queue table
    return out


# the question a scope check asks when the only files outside the sprint's list are in commits
# that say they are someone else's: made while the sprint's session ran, with no record
OWNER_KIND = "commit_owner"
NOT_OURS = "not this sprint's work: leave the commit and judge the sprint without it"
OURS = "this sprint's work: the session takes the change out with a new commit"
# nobody who could say: the commit stays, the scope check lets it pass, and the code review sees it
# and judges it as part of the sprint (engine._judge_in_review)
JUDGED = "judged in the review: the review looks at the change as part of the sprint"


def owner_answer(answer) -> str:
    """NOT_OURS, OURS, JUDGED or '' (the answer says neither). The option's words before its colon
    count, or a plain yes or no to the question ("Is this T1's work?")."""
    said = _said(answer)
    for want, plain in ((NOT_OURS, ("no", "not ours")), (OURS, ("yes", "ours")),
                        (JUDGED, ())):
        if said.startswith(want.partition(":")[0].lower()) or said.strip(" .!") in plain:
            return want
    return ""


def _said(answer) -> str:
    a = answer
    if isinstance(a, dict):
        a = next((a[k] for k in ("option", "choice", "answer", "decision", "resolution",
                                 "strategy") if a.get(k)), "")
    return " ".join(str(a or "").split()).lower()


def cleared(store, P, t: dict, answer: str = NOT_OURS) -> set:
    """The commits the owner or the Lead said are not this sprint's (OWNER_KIND decisions); with
    `answer` OURS, those they said are; with JUDGED, those the review looks at."""
    out: set = set()
    try:
        rows = store.q("SELECT evidence, answer FROM decisions WHERE project_id=? AND task_id=? "
                       "AND kind=? AND status='answered'",
                       (P.id, str(t.get("task_id") or ""), OWNER_KIND))
    except Exception:                                             # noqa: BLE001
        return out                                      # a store without decisions
    for r in rows:
        try:
            said, evidence = json.loads(r["answer"] or "null"), json.loads(r["evidence"] or "{}")
        except (TypeError, ValueError):
            continue
        if owner_answer(said) == answer:
            out |= {str(x) for x in evidence.get("commits") or []}
    return out


def foreign(store, P, t: dict, base: str, head: str, claimed: dict) -> Optional[set]:
    """The commits of `claimed` ({sha: the sprint id it names, or ''}) that are not this task's
    work (see above); None when git or the store cannot say."""
    if not claimed:
        return set()
    if store is None:
        return None
    try:
        return _Range(store, P, t, base, head).foreign(claimed)
    except Exception:                                             # noqa: BLE001
        return None


def other_sprints(store, P, t: dict, base: str, head: str, subjects) -> Optional[set]:
    """The commits among `subjects` ([(sha, subject)]) that are another sprint's work: the
    subject names it, and the records agree. None: the records cannot be read."""
    tid = str(t.get("task_id") or "")
    return foreign(store, P, t, base, head, {
        sha: sprint_owner(subj) for sha, subj in subjects if other_sprint(subj, tid)})


def _claims(P, t: dict, base: str, head: str, prep: tuple = ()) -> dict:
    """{sha: the sprint id it names, or ''} of the commits that say they are not this task's."""
    mine, tid = commits(t), str(t.get("task_id") or "")
    # 2026-11-03 PT-3: the owner's concept-art chat committed docs/design files to master
    # mid-sprint ("docs: ...", "plans: MAP-5 ..."); scope blamed PT-3 twice and it went to a
    # decision. A commit from an operator's Claude Code chat (Co-Authored-By: Claude trailer)
    # that does not carry this sprint's own prefix is never the session's change.
    try:
        fn = getattr(P.ws, "operator_commits", None)
        operator = set(fn(base, head) or ()) if callable(fn) else set()
    except Exception:                                             # noqa: BLE001
        operator = set()
    try:
        return {sha: ("" if sha in operator else sprint_owner(subj))
                for sha, subj in P.ws.commits(base, head)
                if sha not in mine and (other_sprint(subj, tid) or prep_commit(subj, prep)
                                        or (sha in operator and sprint_owner(subj) != tid))}
    except Exception:                                             # noqa: BLE001
        return {}


def leads_own(store, P, t: dict, base: str, head: str, shas) -> bool:
    """Whether one of `shas` may be the Lead's own commit (made while a Lead session of `t` that
    may write had the checkout): the Lead does not answer for those. Unknown counts as yes."""
    try:
        return bool(set(shas) & _Range(store, P, t, base, head).window(t, "lead"))
    except Exception:                                             # noqa: BLE001
        return True


def agent_files(P, t: dict, base: str, head: str, prep: tuple = (), store=None,
                judged=frozenset()) -> Optional[set]:
    """Files changed base..head by commits the coordinator did NOT make and no other
    sprint made (nor a prep-queue landing, when `prep` lists entry messages), or None when
    git can't say (callers then treat every changed file as the agent's). `store`: the
    coordinator's store; without one a claim cannot be checked and is not believed. `judged`:
    commits left out as well (the scope check's, whose changes the review looks at)."""
    mine = commits(t) | by_hand(t) | set(judged)
    others = foreign(store, P, t, base, head, _claims(P, t, base, head, prep)) or set()
    if not mine and not others:
        return None
    try:
        per = P.ws.commit_files(base, head)
    except Exception:                                             # noqa: BLE001
        return None
    out: set = set()
    for sha, files in per:
        if sha not in mine and sha not in others:
            out.update(f.replace("\\", "/") for f in files)
    edits = merge_edits(P, t, base, head, store, mine | others)
    return None if edits is None else out | edits


def disputed(store, P, t: dict, base: str, head: str, files: list, prep: tuple = ()) -> tuple:
    """([(sha, subject, [files])], whole) for the commits that say they are someone else's, that
    no record speaks for, and that changed one of `files`: what a scope failure is about when the
    owner committed on main while the sprint's session ran. `whole`: nothing else of this
    sprint's changed any of `files`."""
    claims = _claims(P, t, base, head, prep)
    theirs = foreign(store, P, t, base, head, claims) or set()
    left, want = set(claims) - theirs, {str(f).replace("\\", "/") for f in files}
    if not left:
        return [], False
    subjects, mine = dict(P.ws.commits(base, head)), commits(t) | by_hand(t)
    out, own = [], set()
    edits = _merge_edits(P, t, base, head, store, mine | theirs)
    # a merge has no files of its own in commit_files: what was changed in it is its own
    merged = {sha: fs for sha, fs in (edits or {}).items() if sha in left and fs}
    for sha, fs in [*P.ws.commit_files(base, head), *merged.items()]:
        hit = {f.replace("\\", "/") for f in fs} & want
        if not hit or sha in theirs or sha in mine:
            continue
        if sha in left:
            out.append((sha, subjects.get(sha, ""), sorted(hit)))
        else:
            own |= hit
    rest = {f for sha, fs in (edits or {}).items() if sha not in merged for f in fs}
    return out, bool(out) and edits is not None and not own and not (rest & want)


def merge_edits(P, t: dict, base: str, head: str, store, skip: set) -> Optional[set]:
    """Every file one of these merges changed (_merge_edits), or None."""
    got = _merge_edits(P, t, base, head, store, skip)
    return None if got is None else {f for fs in got.values() for f in fs}


def _merge_edits(P, t: dict, base: str, head: str, store, skip: set) -> Optional[dict]:
    """{merge commit: the files it changed itself}: what it holds differs from what git makes of its two
    sides (commit_files lists none for a merge, so an edit made in one was nobody's; one that
    puts an old version back is an edit too). A clean automatic merge has none. Merges from
    outside this task's own sessions, and those of `skip`, are not its. None: git cannot say."""
    def read() -> list:
        def log(*flags: str) -> list:
            return parse_named(P.ws.run("log", *flags, "--format=%x1e%H", "--name-only",
                                        "--no-renames", f"{base}..{head}", "--"))
        two = ("--min-parents=2", "--max-parents=2")
        try:
            got = log("--remerge-diff", *two)
        except GitError:                                # git before 2.35
            got = log("-c", *two)
        # git cannot make a merge of three or more again: everything it changed on the first
        # side counts. Foundry makes none
        if any(len(ps) > 2 for ps in _Range(None, P, t, base, head).parents.values()):
            try:
                got += log("--diff-merges=first-parent", "--min-parents=3")
            except GitError:                            # git before 2.31
                got += log("-m", "--min-parents=3")
        return got
    try:
        got = _once(P, base, head, "merges", read)
        if not got:
            return {}
        own = None
        if store is not None:
            r = _Range(store, P, t, base, head)
            own, skip = r.window(t), skip | r.spoken_for()
    except Exception:                                             # noqa: BLE001
        return None
    out: dict = {}
    for sha, files in got:
        if sha not in skip and (own is None or sha in own):
            out.setdefault(sha, set()).update(f.replace("\\", "/") for f in files)
    return out


def only_coordinator(P, t: dict, base: str, head: str, files: list, prep: tuple = (),
                     store=None, judged=frozenset()) -> list:
    """The subset of `files` that only coordinator commits touched in base..head."""
    agent = agent_files(P, t, base, head, prep, store, judged)
    if agent is None:
        return []
    return [f for f in files if f.replace("\\", "/") not in agent]


# ---- plan checklist ticks (B4) --------------------------------------------------------

_BOX = re.compile(r"^(\s*(?:[-*+]|\d+[.)])\s*)\[( |~|-|/)\](\s*)(.*)$")
_DONE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s*\[[xX]\]")


def tick_lines(text: str, verified: dict) -> tuple[str, list]:
    """Tick open checklist rows of `text` whose wording matches one of `verified`
    ({regex: evidence line}). The final CLOSE row (the last row) is never ticked:
    it belongs to closeout. CRLF files keep their line ends. Returns (new text,
    [ticked row texts])."""
    lines = text.split("\n")
    bare = [ln[:-1] if ln.endswith("\r") else ln for ln in lines]
    rows = [i for i, ln in enumerate(bare) if _BOX.match(ln) or _DONE.match(ln)]
    if not rows:
        return text, []
    last = rows[-1]
    ticked = []
    for i in rows:
        m = _BOX.match(bare[i])
        if i == last or not m:
            continue
        body = m.group(4)
        for pat, ev in verified.items():
            if re.search(pat, body, re.I):
                end = lines[i][len(bare[i]):]
                lines[i] = (f"{m.group(1)}[x]{m.group(3)}{body} (verified by the coordinator: "
                            f"{ev}){end}")
                ticked.append(body[:160])
                break
    return "\n".join(lines), ticked


def runner_paths(dirty: list, patterns: list, exact: set) -> list:
    """Dirty paths that are the runner's own outputs (patterns or exact capture paths)."""
    return sorted({p.replace("\\", "/") for _, p in dirty
                   if matches_any(p, patterns) or p.replace("\\", "/") in exact})
