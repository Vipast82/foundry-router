"""What became of each session of a finished sprint (v0.181.421).

One row per implementer session of a COMPLETE sprint: whether what it committed is in the
result, and whether what it handed over was sent back.

  accepted    at least one of its commits is in the result
  repaired    the same, but its hand-over failed a check, a gate or a review; the row names the
              session that came after and passed
  dropped     it made commits and none is in the result
  no_commit   it made none (reading, planning, a gate, closing). Never "code that worked"
  not_known   it cannot be told, with the reason

A grade is about the session, not about each step in it: "the sprint was accepted, and this
session's commits are in it". The labels of single model calls stay as they are.

Everything here is worked out from the coordinator's records and from git, and only reads both:
a sprint can be graded from a database opened with mode=ro, in any checkout. `sweep` writes the
rows into the coordinator's store and sends them to the router; `Backfill` does that for the
sprints that finished before.

A commit is looked for in the result by what does not change when history is rewritten: the
commit itself, what the coordinator reworded it to, its author time with its subject, and its
patch. What none of these finds is `dropped` only when the result's files do not hold its lines
either (a squash keeps those), else `not_known`.
"""

from __future__ import annotations

import collections
import json
import os
import sqlite3
import subprocess
import threading
import time
import urllib.parse
from typing import Callable, Iterable, Optional

from . import bookkeeping as BK
from . import procjob
from . import states as S
from .adapters.git import git_env, unquote

VERSION = 1                       # of the rules below: a sprint graded by older ones is done again
GRADES = ("accepted", "repaired", "dropped", "no_commit", "not_known")
MAX_COMMITS = 40                  # of a session's commits, kept in its row
MAX_FILES = 400                   # of a sprint's own files
FEW_LINES = 2                     # fewer than this many lines do not say whose they are
LIVE_TRACK = ("planned", "running", "merging", "failed")      # its work may still reach main

WHY = {
    # repaired
    "check": "a check failed on what it handed over",
    "gate": "the game's gate failed on what it handed over",
    "review": "the review asked for changes",
    "picture": "the picture review asked for changes",
    "owner": "the owner asked for changes",
    "closing": "the closing check failed",
    "merged": "the checks after its merge failed, and the sprint was opened again",
    # dropped
    "not_in_result": "its commits are not in the approved work",
    "taken_back": "its commits were taken back before the sprint was approved",
    "track_given_up": "its track was given up",
    # not known
    "no_start_or_end": "where the session started or ended was not recorded",
    "commit_gone": "its last commit is no longer in the repository",
    "head_gone": "the approved commit is no longer in the repository",
    "squashed": "its lines are in the result under another commit",
    "rewritten": "a commit of the same moment is in the result, with another subject and content",
    "by_hand": "its track was put on main by hand",
    "unclear": "it cannot be told whether its lines are in the result",
    "rewrote": "it rewrote commits from before it",
    "names_other": "its commits name another sprint, and no session of that one ran then",
    "no_name": "its commits on the main checkout name no sprint",
    "only_merges": "it only made merges",
    # accepted, but not at once
    "same_session": "sent back once, and put right in the same session",
}


class GitGone(RuntimeError):
    """git cannot be asked (no repository there, or no such branch)."""


# ---- git ------------------------------------------------------------------------------------

class Git:
    """Reads one repository, and takes no lock in it."""

    def __init__(self, path: str, timeout: float = 300):
        self.path, self.timeout = path, timeout

    def __call__(self, *args, input: Optional[str] = None, check: bool = True) -> str:
        try:
            r = procjob.run_tree(["git", "-C", self.path, *args], text=True, encoding="utf-8",
                                 errors="replace", timeout=self.timeout, input=input,
                                 env=git_env(None, GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0"))
        except (OSError, subprocess.TimeoutExpired) as e:
            raise GitGone(f"git {args[0]}: {type(e).__name__}") from None
        if check and r.returncode != 0:
            raise GitGone(f"git {args[0]}: {(r.stderr or r.stdout).strip()[:300]}")
        return r.stdout if r.returncode == 0 else ""


Commit = collections.namedtuple("Commit", "sha parents at ct subject chat")
_FORMAT = "--format=%H%x1f%P%x1f%at%x1f%ct%x1f%s%x1f%(trailers:key=Co-Authored-By,valueonly,separator=%x1e)"


def _parse(text: str) -> list:
    out = []
    for line in text.split("\n"):                       # splitlines() cuts at %x1e too
        p = line.rstrip("\r").split("\x1f")
        if len(p) != 6:
            continue
        # an owner's Claude Code chat signs its commits; a sprint's session never does
        chat = any(w.strip().lower().startswith("claude") for w in p[5].split("\x1e"))
        out.append(Commit(p[0], p[1].split(), int(p[2] or 0), int(p[3] or 0), p[4], chat))
    return out


def names(subject: str, known: Iterable[str] = ()) -> list:
    """The sprint names a subject begins with, each with the subject from there on: a history that
    was reworded more than once has several, the real one last ("T1: T2: the shop" is T2's)."""
    out, s = [], str(subject or "")
    while True:
        m = BK._PREFIX.match(s)
        if not m or not (m.group(1) in known or BK._is_sprint_id(m.group(1))):
            return out
        out.append((m.group(1), s))
        s = s[m.end():].lstrip()


def _line(message: str) -> str:
    """A commit message's subject as git prints it."""
    return " ".join(str(message or "").strip().split("\n\n")[0].split())


class History:
    """The commits of the game's main branch, and those of its sprints that main does not hold
    as they were."""

    def __init__(self, git: Git, branch: str, known: Iterable[str] = ()):
        """`known`: the project's sprints; "T1: Phase2: ..." names T1 and no sprint Phase2."""
        self.git, self.branch, self.known = git, branch, frozenset(known)
        ref = f"refs/heads/{branch}"
        self.tip = git("rev-parse", "--verify", "--quiet", ref, check=False).strip()
        if not self.tip:
            raise GitGone(f"no branch {branch} in {git.path}")
        self.rows: dict = {}
        self.twins: dict = collections.defaultdict(list)      # (author time, subject) -> main's
        self.moment: dict = collections.defaultdict(list)     # author time -> main's
        self.owner: dict = collections.defaultdict(list)      # sprint id in the subject -> main's
        for c in _parse(git("log", _FORMAT, self.tip, "--")):
            self.rows[c.sha] = c
            self.twins[(c.at, c.subject)].append(c.sha)
            self.moment[c.at].append(c.sha)
            who = self.sprint_of(c.subject)
            if who:
                self.owner[who].append(c.sha)
        self.main = frozenset(self.rows)
        self._closed: "collections.OrderedDict" = collections.OrderedDict()
        self._reverts: dict = collections.defaultdict(list)   # commit -> [(when, the revert)]
        self._more: list = []                                 # of these, a sprint's own
        self._read_reverts(self.tip, "--")
        self._patch: dict = {}

    def sprint_of(self, subject: str) -> str:
        """The sprint a subject names: the last known one of the names it begins with."""
        return next((n for n, _ in reversed(names(subject, self.known)) if n in self.known), "")

    def _read_reverts(self, *refs) -> list:
        """The reverts of a range, by git's own words in them. One of a merge takes back what the
        merge brought in."""
        text = self.git("log", "--format=%H%x1f%at%x1f%b%x1d", "--fixed-strings",
                        "--grep=This reverts commit ", *refs, check=False)
        new = []
        for rec in text.split("\x1d"):
            p = rec.strip("\n").split("\x1f")
            if len(p) != 3:
                continue
            for line in p[2].splitlines():
                if not line.startswith("This reverts commit "):
                    continue
                sha = line.split()[3].rstrip(".,")
                back = [sha]
                if len(self.rows[sha].parents if sha in self.rows else ()) > 1:
                    back += [c.sha for c in self.between(self.rows[sha].parents[0], sha)]
                for x in dict.fromkeys(back):
                    self._reverts[x].append((int(p[1] or 0), p[0]))
                    new.append(x)
        return new

    def taken_back(self, sha: str, by: float, deep: int = 0) -> bool:
        """Whether `sha` was taken back at the moment `by`. A revert that was itself taken back
        undoes nothing."""
        return any(ts <= by and not (deep < 20 and self.taken_back(x, by, deep + 1))
                   for ts, x in self._reverts.get(sha) or ())

    def add_reverts(self, heads: Iterable[str]) -> None:
        """The reverts of commits that main does not hold (`forget` drops them)."""
        heads = [h for h in dict.fromkeys(heads) if h in self.rows and h not in self.main]
        if heads:
            self._more += self._read_reverts(*heads, "--not", self.tip, "--")

    def add(self, shas: Iterable[str]) -> None:
        """Read the commits behind `shas` that main does not hold."""
        want = sorted({s for s in shas if s and s not in self.rows})
        if not want:
            return
        for c in _parse(self.git("log", "--ignore-missing", _FORMAT, "--stdin",
                                 input="\n".join([*want, "--not", self.tip]) + "\n", check=False)):
            self.rows.setdefault(c.sha, c)

    def forget(self) -> None:
        """Drop what `add` read (a sprint's own commits are asked for once)."""
        for sha in [s for s in self.rows if s not in self.main]:
            del self.rows[sha]
        for k in [k for k in self._closed if k not in self.main]:
            del self._closed[k]
        for x in self._more:
            self._reverts[x] = [r for r in self._reverts[x] if r[1] in self.main]
        self._more = []

    def behind(self, sha: str) -> frozenset:
        """`sha` and every commit behind it that is known here."""
        if sha in self._closed:
            self._closed.move_to_end(sha)
            return self._closed[sha]
        seen, todo = set(), [sha]
        while todo:
            x = todo.pop()
            if x in seen or x not in self.rows:
                continue
            seen.add(x)
            todo.extend(self.rows[x].parents)
        self._closed[sha] = frozenset(seen)
        while len(self._closed) > 6:
            self._closed.popitem(last=False)
        return self._closed[sha]

    def between(self, start: str, end: str) -> list:
        """The commits of start..end, oldest first."""
        if start == end:
            return []
        old, seen, todo = self.behind(start), set(), [end]
        while todo:
            x = todo.pop()
            if x in seen or x in old or x not in self.rows:
                continue
            seen.add(x)
            todo.extend(self.rows[x].parents)
        return sorted((self.rows[x] for x in seen), key=lambda c: (c.ct, c.at, c.sha))

    def chain(self, start: str, end: str, own: Callable = lambda c: False) -> list:
        """What a session in one checkout can have made between two points, oldest first: the line
        that leads back to `start`, else by first parents. What a merge brought in is not in it. A
        track moved onto a merge into main's line has its own line behind the second parent:
        when both lead back to `start`, that is the one with commits that are the sprint's (`own`)."""
        old = self.behind(start)
        kids: dict = collections.defaultdict(list)
        for c in self.between(start, end):
            for p in c.parents:
                kids[p].append(c.sha)
        after, todo = {start}, [start]                        # `start` and what was made on it
        while todo:
            new = [k for k in kids[todo.pop()] if k not in after]
            after.update(new)
            todo += new
        out, x = [], end
        while x in self.rows and x not in old:
            out.append(self.rows[x])
            up = self.rows[x].parents or [""]
            back = [p for p in up if p in after] or up[:1]
            if len(back) > 1 and not any(map(own, self.between(back[1], back[0]))) and \
                    any(map(own, self.between(back[0], back[1]))):
                back = back[1:]
            x = back[0]
        return out[::-1]

    def patches(self, shas: Iterable[str]) -> dict:
        """{commit: its patch id} (a merge and an empty commit have none)."""
        want = [s for s in dict.fromkeys(shas) if s not in self._patch]
        for i in range(0, len(want), 100):
            part = want[i:i + 100]
            text = self.git("log", "--no-walk=unsorted", "--ignore-missing", "--stdin", "-p",
                            "--no-color", "--no-ext-diff", "--no-textconv", "--full-index",
                            "--format=commit %H", input="\n".join(part) + "\n", check=False)
            for s in part:
                self._patch[s] = ""
            for line in self.git("patch-id", "--stable", input=text, check=False).splitlines():
                ids = line.split()
                if len(ids) == 2:
                    self._patch[ids[1]] = ids[0]
        return {s: self._patch.get(s, "") for s in shas}

    def change(self, sha: str) -> tuple:
        """({path: the lines it added}, {path: the file it left, by its content's id},
        [paths it removed]) of one commit; None when git cannot say."""
        text = self.git("diff-tree", "-p", "--root", "--no-commit-id", "-U0", "--no-color",
                        "--no-renames", "--no-ext-diff", "--no-textconv", "--full-index", sha,
                        check=False)
        return _patch(text) if text else None

    def there(self, change: Optional[tuple], head: str) -> Optional[bool]:
        """Whether `head` holds what a commit did: its work is there under another commit. None
        when that cannot be told."""
        if change is None:
            return None
        added, blobs, gone = change
        total = found = 0
        for p, lines in list(added.items())[:60]:
            have = {x.strip() for x in self.git("show", f"{head}:{p}", check=False).split("\n")}
            total += len(lines)
            found += len(lines & have)
        if total >= FEW_LINES:
            return found * 3 >= total
        if any(self._blob(head, p) == b for p, b in list(blobs.items())[:60]):
            return True
        if not blobs and gone and not any(self._blob(head, p) for p in gone[:60]):
            return True
        return None

    def since(self, ts: float, paths: list) -> tuple:
        """({path: every line that came to these files on main since then}, {path: every content
        they had}): work put on main by hand is found also when it was changed again later."""
        text = self.git("log", "--first-parent", "-m", "-p", "-U0", "--no-color", "--no-renames",
                        "--no-ext-diff", "--no-textconv", "--full-index", "--format=",
                        f"--since={int(ts)}", self.tip, "--", *[f":(literal){p}" for p in paths],
                        check=False)
        lines: dict = collections.defaultdict(set)
        ids: dict = collections.defaultdict(set)
        _patch(text, lines, ids)
        return lines, ids

    def _blob(self, sha: str, path: str) -> str:
        return self.git("rev-parse", "--verify", "--quiet", f"{sha}:{path}", check=False).strip()

    def files(self, shas: Iterable[str]) -> list:
        """The files these commits left behind, newest commit's word first."""
        want = sorted(set(shas), key=lambda s: -(self.rows[s].ct if s in self.rows else 0))
        state: dict = {}
        for i in range(0, len(want), 200):
            text = self.git("log", "--no-walk=unsorted", "--ignore-missing", "--stdin",
                            "--name-status", "--no-renames", "--format=%x1e",
                            input="\n".join(want[i:i + 200]) + "\n", check=False)
            for line in text.split("\n"):
                kind, tab, name = line.rstrip("\r").partition("\t")
                if tab and name:
                    state.setdefault(unquote(name), kind)
        return [p for p, kind in state.items() if not kind.startswith("D")]


def _patch(text: str, added=None, every=None) -> tuple:
    """A patch's added lines (short ones say nothing), what each file became, and what it removed.
    `added`, `every`: collect over many commits there."""
    added = collections.defaultdict(set) if added is None else added
    blobs, gone = {}, []
    path = old = ident = ""
    for line in text[:60_000_000].split("\n"):
        if line.startswith("diff --git "):
            path = old = ident = ""
        elif line.startswith("index ") and ".." in line:
            ident = line[6:].split(" ")[0].split("..")[1]
        elif line.startswith("--- ") and not path:
            old = "" if line == "--- /dev/null" else unquote(line[4:].rstrip("\t\r"))[2:]
        elif line.startswith("+++ ") and not path:
            if line == "+++ /dev/null":
                gone.append(old)
                continue
            path = unquote(line[4:].rstrip("\t\r"))[2:]
            blobs[path] = ident
            if every is not None:
                every[path].add(ident)
        elif line.startswith("Binary files ") and " and " in line:
            name = unquote(line[line.rindex(" and ") + 5:].rsplit(" differ", 1)[0])
            if name == "/dev/null":
                gone.append(unquote(line[13:line.rindex(" and ")])[2:])
                continue
            blobs[name[2:]] = ident
            if every is not None:
                every[name[2:]].add(ident)
        elif line.startswith("+") and path and len(line.strip("+ \t\r")) >= 12:
            added[path].add(line[1:].strip())
    return added, blobs, gone


# ---- the coordinator's records ------------------------------------------------------------------

def _js(v, default=None):
    try:
        out = json.loads(v) if v else default
    except (TypeError, ValueError):
        return default
    return default if out is None else out


class Records:
    """What the coordinator wrote down about one project's sprints. `q(sql, args)` reads it."""

    def __init__(self, q: Callable, project: str):
        self.q, self.project = q, project
        self.tables = {r["name"] for r in q("SELECT name FROM sqlite_master WHERE type='table'")}
        self.tasks = {}
        self.coordinator: set = set()             # commits the coordinator made
        self.said: dict = collections.defaultdict(list)     # subject of one -> when it made it
        for r in q("SELECT task_id, state, head_sha, reviewed_sha, base_sha, data FROM tasks "
                   "WHERE project_id=?", (project,)):
            d = _js(r.pop("data"), {})
            r["map"] = d.get("commit_map") or {}
            r["base"] = d.get("task_base") or r["base_sha"] or ""
            # not this sprint's: the coordinator's own ones, and what landed from tracks and repo
            # changes while it was open (tracks/merge.py). Those are some other sprint's work
            r["not_its"] = set(d.get(BK.KEY) or []) | set(d.get(BK.OWNER_KEY) or [])
            self.tasks[r["task_id"]] = r
        for r in q("SELECT ts, detail FROM events WHERE kind='coordinator_commit' AND project_id=?",
                   (project,)):
            d = _js(r["detail"], {})
            self.coordinator.add(str(d.get("sha") or ""))
            if d.get("message"):
                self.said[_line(d["message"])].append(float(r["ts"] or 0))
        self.prep: tuple = ()
        if "prep_queue" in self.tables:
            rows = q("SELECT sha, message FROM prep_queue WHERE project_id=? AND status='landed'",
                     (project,))
            self.coordinator |= {r["sha"] for r in rows if r["sha"]}
            self.prep = tuple(m for m in {str(r["message"] or "").strip() for r in rows}
                              if len(m) >= 12)
        self.coordinator.discard("")
        self.tracks = []
        for r in q("SELECT name, state, sprints, data, created_ts FROM tracks WHERE project_id=? "
                   "ORDER BY created_ts", (project,)) if "tracks" in self.tables else ():
            d = _js(r["data"], {})
            self.tracks.append({"name": r["name"], "state": r["state"] or "",
                                "sprints": _js(r["sprints"], []), "spans": d.get("ff_spans") or [],
                                "delivered": bool(d.get("delivered"))})
        self._queued = {r["task_id"]: r["track"] or "" for r in q(
            "SELECT task_id, track FROM queue WHERE project_id=?", (project,))}
        self._landed: dict = {}
        self.busy: dict = collections.defaultdict(list)        # sprint -> when a session of it ran
        for r in q("SELECT task_id, created_ts, ended_ts FROM sessions WHERE project_id=? AND "
                   "role IN ('implementer','lead')", (project,)):
            if r["created_ts"]:
                self.busy[r["task_id"]].append((r["created_ts"], r["ended_ts"] or time.time()))

    def coordinators(self, c: Commit) -> bool:
        """Whether the coordinator made a commit: by its record of it, or, when the history was
        rewritten since, by that record's words and moment."""
        if c.sha in self.coordinator:
            return True
        for s in [c.subject, *[tail for _, tail in names(c.subject, self.tasks)]]:
            if any(-60 <= c.at - ts <= 10 for ts in self.said.get(_line(s)) or ()):
                return True
        return False

    def ran(self, task: str, c: Commit) -> bool:
        """Whether a session of `task` ran when a commit was made."""
        return any(lo - 120 <= x <= hi + 120 for lo, hi in self.busy.get(task) or ()
                   for x in (c.at, c.ct))

    def track_of(self, task: str) -> Optional[dict]:
        """The track a sprint ran on, None on the main checkout."""
        named = self._queued.get(task)
        if named == "":
            return None
        rows = [t for t in self.tracks if t["name"] == named] if named else \
            [t for t in self.tracks if task in t["sprints"]]
        return rows[-1] if rows else None

    def track_word(self, task: str) -> str:
        """The part of a track's state a grade depends on; it changes when the grade may."""
        t = self.track_of(task)
        if t is None:
            return ""
        state = "live" if t["state"] in LIVE_TRACK else t["state"]
        return f"{t['name']}:{state}{':by hand' if t['delivered'] else ''}"

    def done(self) -> list:
        """[(sprint, when it finished)] of the COMPLETE sprints, oldest first."""
        last = {r["task_id"]: r["ts"] for r in self.q(
            "SELECT task_id, MAX(ts) AS ts FROM transitions WHERE project_id=? AND to_state=? "
            "GROUP BY task_id", (self.project, S.COMPLETE))}
        out = [(t, float(last[t])) for t, r in self.tasks.items()
               if r["state"] == S.COMPLETE and last.get(t)]
        return sorted(out, key=lambda x: (x[1], x[0]))

    def landed(self, hist: History, but: str) -> frozenset:
        """The commits other tracks than `but` brought to main (tracks/merge.py records each step)."""
        if but not in self._landed:
            out: set = set()
            for t in self.tracks:
                if t["name"] != but:
                    for span in t["spans"]:
                        if len(span) == 2 and span[1] in hist.rows and span[0] in hist.rows:
                            out |= {c.sha for c in hist.between(span[0], span[1])}
            self._landed[but] = frozenset(out)
        return self._landed[but]

    def mapped(self, task: str, sha: str) -> str:
        """What the coordinator reworded `sha` to, or `sha`."""
        return BK._mapped({"data": {"commit_map": (self.tasks.get(task) or {}).get("map") or {}}},
                          sha)


def _infra(text: str) -> bool:
    from .autoheal import infra_signature
    return bool(infra_signature(text))


# what a step forward says about work that was sent back: past which of these it got
_CHECKED = ("check", "gate")
_REVIEWED = (*_CHECKED, "review", "merged")
_ALL = (*_REVIEWED, "closing", "picture", "owner")
PAST = {(S.VERIFYING, S.REVIEWING): _CHECKED, (S.REVIEWING, S.APPROVED): _REVIEWED,
        (S.CLOSING, S.AWAITING_HUMAN): (*_REVIEWED, "closing"), (S.AWAITING_HUMAN, S.CLOSING): _ALL,
        (S.AWAITING_HUMAN, S.COMPLETE): _ALL, (S.CLOSING, S.COMPLETE): _ALL}


# ---- one sprint -------------------------------------------------------------------------------------

class Sprint:
    """The sessions of one COMPLETE sprint, graded."""

    def __init__(self, rec: Records, hist: History, task: str, done_ts: float):
        self.rec, self.hist, self.task, self.done_ts = rec, hist, task, done_ts
        self.row = rec.tasks[task]
        q, key = rec.q, (rec.project, task)
        self.sessions = []
        for r in q("SELECT session_id, run_id, phase, created_ts, ended_ts, data FROM sessions "
                   "WHERE project_id=? AND task_id=? AND role='implementer' AND created_ts<=? "
                   "ORDER BY created_ts, session_id", (*key, done_ts)):
            d = _js(r.pop("data"), {})
            r["start"] = str(d.get("head_start") or d.get("prompt_head") or "")
            r["end"] = str(d.get("head_end") or d.get("end_head") or "")
            self.sessions.append(r)
        self.moves = []
        for r in q("SELECT ts, from_state, to_state, evidence, actor FROM transitions WHERE project_id=? "
                   "AND task_id=? AND ts<=? ORDER BY id", (*key, done_ts)):
            r["ev"] = _js(r.pop("evidence"), {})
            self.moves.append(r)
        self._second_source()
        self.reviews = {r["review_id"]: r for r in q(
            "SELECT review_id, reviewed_sha, verdict, valid, ts FROM reviews WHERE project_id=? "
            "AND task_id=? AND ts<=? ORDER BY ts", (*key, done_ts))}
        good = [r for r in self.reviews.values() if r["valid"] and r["verdict"] == "APPROVED"
                and r["reviewed_sha"]]
        self.approved = str(good[-1]["reviewed_sha"] if good else self.row["head_sha"] or "")
        self.last = str(self.row["head_sha"] or self.approved)      # with what the closing added
        self.not_ours = self._cleared()
        t = rec.track_of(task)
        self.track = t["name"] if t else ""
        self.track_state = t["state"] if t else ""
        self.by_hand = bool(t and t["delivered"])
        hist.add([x for s in self.sessions for x in (s["start"], s["end"])]
                 + [rec.mapped(task, s["end"]) for s in self.sessions] + [self.approved, self.last])
        self.result: set = set()                    # what the approved work holds and main does not
        for head in {self.approved, self.last}:
            if head in hist.rows and head not in hist.main:
                self.result |= {x for x in hist.behind(head) if x not in hist.main}
        self.result_keys = {(hist.rows[x].at, hist.rows[x].subject) for x in self.result}
        hist.add_reverts([self.approved, self.last])
        self._main_since: Optional[tuple] = None

    def _second_source(self) -> None:
        """Start and end from the transitions, for a session whose own record has none."""
        by = {s["session_id"]: s for s in self.sessions}
        for m in self.moves:
            s = by.get(m["ev"].get("session_id"))
            if s is None:
                continue
            if m["to_state"] == S.IMPLEMENTING and not s["start"]:
                s["start"] = str(m["ev"].get("base_sha") or "")
            elif m["from_state"] == S.IMPLEMENTING and not s["end"]:
                s["end"] = str(m["ev"].get("head_sha") or "")

    def _cleared(self) -> set:
        """The commits the owner or the Lead said are not this sprint's."""
        if "decisions" not in self.rec.tables:
            return set()
        out: set = set()
        for r in self.rec.q("SELECT evidence, answer FROM decisions WHERE project_id=? AND task_id=? "
                            "AND kind=? AND status='answered'",
                            (self.rec.project, self.task, BK.OWNER_KIND)):
            if BK.owner_answer(_js(r["answer"])) == BK.NOT_OURS:
                out |= {str(x) for x in _js(r["evidence"], {}).get("commits") or []}
        return out

    # -- whose commit ------------------------------------------------------------------------

    def _name(self, c: Commit) -> str:
        """The sprint a commit names, by its own subject or by the one it got later."""
        hist, new = self.hist, self.rec.mapped(self.task, c.sha)
        later = [hist.rows[new].subject] if new != c.sha and new in hist.rows else []
        later += [hist.rows[x].subject for x in hist.moment.get(c.at) or ()
                  if c.subject and hist.rows[x].subject.endswith(c.subject)]
        return next((n for n in map(hist.sprint_of, [c.subject, *later]) if n), "")

    def whose(self, c: Commit) -> str:
        """"" for the sprint's own, "other" for the coordinator's, another sprint's or the owner's;
        "names_other" or "no_name" when it cannot be told."""
        rec, sha = self.rec, self.rec.mapped(self.task, c.sha)
        if rec.coordinators(c) or sha in rec.coordinator or {c.sha, sha} & self.not_ours or \
                {c.sha, sha} & self.row["not_its"]:
            return "other"
        who = self._name(c)
        if who == self.task:
            return ""
        if c.sha in rec.landed(self.hist, self.track):
            return "other"
        if who:
            return "other" if rec.ran(who, c) else "names_other"
        if c.chat or BK.prep_commit(c.subject, rec.prep):
            return "other"
        if names(c.subject, rec.tasks):
            return "names_other"                      # a sprint the records do not know
        return "" if self.track else "no_name"

    # -- where a commit went -------------------------------------------------------------------

    def fate(self, c: Commit) -> tuple:
        """("in" | "out" | "?", main's commit or "", why)."""
        hist, names = self.hist, [c.sha]
        new = self.rec.mapped(self.task, c.sha)
        if new != c.sha:
            names.append(new)
        on_main = next((n for n in names if n in hist.main), "")
        known = [hist.rows[n] for n in names if n in hist.rows]
        if not on_main:
            for k in known:
                on_main = next(iter(hist.twins.get((k.at, k.subject)) or ()), "")
                if on_main:
                    break
        moment = [x for x in hist.moment.get(c.at) or ()]
        if not on_main:
            # the same moment and another subject, or the same subject at another moment: only the
            # patch can say
            near = moment + [x for x in hist.owner.get(self.task) or ()
                             if hist.rows[x].subject in {k.subject for k in known}]
            if near:
                mine = hist.patches([c.sha])[c.sha]
                got = hist.patches(near)
                on_main = next((x for x in near if mine and got[x] == mine), "")
        if any(hist.taken_back(x, self.done_ts) for x in {on_main, *names} - {""}):
            return "out", "", "taken_back"
        if on_main:
            return "in", on_main, ""
        if any(n in self.result for n in names) or \
                any((k.at, k.subject) in self.result_keys for k in known):
            if self.track and self.track_state in LIVE_TRACK:
                return "in", "", ""                              # approved, on its way to main
            if self.track_state != "stopped":
                return "?", "", "squashed"
            if self.by_hand:
                return "?", "", "by_hand"
            on = self._on_main(c.sha)
            return ("out", "", "track_given_up") if on is False else \
                ("?", "", "by_hand" if on else "unclear")
        if moment:
            return "?", "", "rewritten"
        head = next((h for h in (self.last, self.approved) if h in hist.rows), "")
        if not head:
            return "?", "", "head_gone"
        on = hist.there(hist.change(c.sha), head)
        if not on:
            on = self._on_main(c.sha) or (None if on is None else False)
        if on is not False:
            return "?", "", "squashed" if on else "unclear"
        return "out", "", "track_given_up" if self.track_state == "stopped" and not self.by_hand \
            else "not_in_result"

    def _on_main(self, sha: str) -> Optional[bool]:
        """Whether main got a commit's lines at any time since the sprint began; None when it
        cannot be told."""
        hist = self.hist
        change = hist.change(sha)
        if change is None:
            return None
        added, blobs, gone = change
        if self._main_since is None:
            mine = [x for s in self.sessions for x in (s["end"],) if x in hist.rows]
            made = {c.sha for x in mine for c in map(hist.rows.get, hist.behind(x))
                    if c.sha not in hist.main}
            paths = in_order(hist.files(made | {sha}))[:200]
            began = float(self.sessions[0]["created_ts"] or 0) if self.sessions else 0
            self._main_since = (set(paths), *hist.since(began, paths)) if paths else (set(), {}, {})
        known, lines, ids = self._main_since
        ask = [p for p in added if p in known]
        total = sum(len(added[p]) for p in ask)
        if total >= FEW_LINES:
            if sum(len(added[p] & lines.get(p, set())) for p in ask) * 3 >= total:
                return True
            return False if len(ask) == len(added) else hist.there(change, hist.tip)
        if any(b in ids.get(p, ()) for p, b in blobs.items()):
            return True
        return hist.there(change, hist.tip)

    # -- was it sent back ----------------------------------------------------------------------

    def _same_work(self, a: str, b: str) -> bool:
        """Whether two heads hold the same work: the same commit, or only the coordinator's own
        commits (a gate's evidence) between them."""
        a, b = (x if x in self.hist.rows else self.rec.mapped(self.task, x) for x in (a, b))
        if not a or not b:
            return False
        if a == b:
            return True
        return a in self.hist.rows and b in self.hist.rows and a in self.hist.behind(b) and \
            all(self.rec.coordinators(c) for c in self.hist.between(a, b))

    def _sent_back(self, i: int, m: dict, end: str) -> str:
        """Why this transition is about the work handed over ("" when it is not). `end`: the head
        at the end of the session before it."""
        ev, frm, to = m["ev"], m["from_state"], m["to_state"]
        if frm == S.COMPLETE and ev.get("repair_of"):
            return "merged"
        if not (to in (S.CHANGES_REQUIRED, S.BLOCKED) or (to == S.IMPLEMENTING and ev.get("fast_lane"))):
            return ""
        if frm == S.REVIEWING:
            rev = self.reviews.get(ev.get("review_id")) or {}
            asked = "CHANGES_REQUIRED" in (ev.get("verdict"), rev.get("verdict")) or \
                (to == S.IMPLEMENTING and ev.get("review_id"))
            if to == S.BLOCKED or not asked or ev.get("route") == "evidence_incomplete":
                return ""
            sha = str(rev.get("reviewed_sha") or "")
            # the same work was approved later: the review changed its mind, not the code
            if sha and any(r["valid"] and r["verdict"] == "APPROVED" and r["ts"] > m["ts"]
                           and self._same_work(sha, str(r["reviewed_sha"] or ""))
                           for r in self.reviews.values()):
                return ""
            return "review"
        said = [str(x) for x in ev.get("findings") or []]
        if ev.get("build_progress") or ev.get("submission_gate"):
            return ""                                 # planned progress, or proof that was missing
        if frm == S.AWAITING_HUMAN and to == S.CHANGES_REQUIRED:
            who = str(m["actor"] or "")
            return "picture" if who.startswith("model:") else \
                "" if who.startswith("coordinator") else "owner"       # its: a picture was missing
        if frm == S.CLOSING and to == S.CHANGES_REQUIRED:
            return "" if said and all(_infra(x) for x in said) else "closing"
        if frm != S.VERIFYING:
            return ""
        vid, sha = str(ev.get("verification_id") or ""), str(ev.get("head_sha") or "")
        rows = self.rec.q("SELECT revision, check_name, result, required, detail FROM verifications "
                          "WHERE set_id=? AND project_id=? AND task_id=?",
                          (vid, self.rec.project, self.task)) if vid else []
        fails = [r for r in rows if r["required"] and r["result"] == "FAIL"]
        if to == S.BLOCKED and not fails:
            return ""
        if rows:
            sha = str(rows[0]["revision"] or sha)
        texts = [f"{r['check_name']}: {r['detail'] or ''}" for r in fails] or said
        if texts and all(_infra(x) for x in texts):
            return ""                                 # what it ran on was broken, not the work
        if any(x["from_state"] == S.VERIFYING and x["to_state"] == S.REVIEWING
               and self._same_work(sha or end, str(x["ev"].get("head_sha") or ""))
               for x in self.moves[i + 1:]):
            return ""                                 # the same work passed afterwards
        return "gate" if ev.get("studio_calls") or ev.get("fast_lane") else "check"

    def _handed(self, made: list) -> list:
        """Per session: {"why": what its hand-over failed on last, "by": the session whose work got
        past that afterwards, its own place when it went on itself, None when no session did}.
        `made`: whether each made commits. What is said of the work is said of the last session
        that made some: one that only closed or read did not hand over anything new."""
        out = [{"why": "", "by": None, "again": False, "open": 0.0} for _ in self.sessions]

        def closes(k: int) -> bool:
            return self.sessions[k]["phase"] == "closeout"
        for i, m in enumerate(self.moves):
            last = sum(1 for s in self.sessions if float(s["created_ts"] or 0) <= m["ts"]) - 1
            if last < 0:
                continue
            if m["to_state"] == S.IMPLEMENTING:
                for h, s in zip(out, self.sessions):
                    if h["open"] and s["session_id"] == m["ev"].get("session_id"):
                        h["again"] = True
            before = [k for k in range(last, -1, -1) if made[k]]
            n = next((k for k in before if not closes(k)), before[0] if before else last)
            why = self._sent_back(i, m, self.sessions[last]["end"])
            if why:
                out[n].update(why=why, by=None, open=m["ts"], again=m["to_state"] == S.IMPLEMENTING
                              and m["ev"].get("session_id") == self.sessions[n]["session_id"])
                continue
            for k, h in enumerate(out):
                if h["open"] and h["why"] in PAST.get((m["from_state"], m["to_state"]), ()):
                    later = [x for x in before if x > k and (
                        not closes(x) or float(self.sessions[x]["created_ts"] or 0) >= h["open"])]
                    h["by"] = next((x for x in later if not closes(x)), later[0] if later else
                                   k if h["again"] else None)
                    h["open"] = 0.0
        return out

    # -- all of it -------------------------------------------------------------------------------

    def _range(self, s: dict) -> tuple:
        """(the session's commits in start..end, older ones it rewrote, why they cannot be told)."""
        hist = self.hist
        if not s["end"] or not s["start"]:
            return [], [], "no_start_or_end"
        if s["start"] == s["end"]:
            return [], [], ""
        end = s["end"] if s["end"] in hist.rows else self.rec.mapped(self.task, s["end"])
        if end not in hist.rows:
            return [], [], "commit_gone"
        start = s["start"] if s["start"] in hist.rows else self.rec.mapped(self.task, s["start"])
        found = self._line_of(s, start, end)
        if start in hist.rows and start in hist.behind(end):
            return found, [], ""
        # history was rewritten on the way (a rebase, commits taken away), or its start is gone:
        # what was made from its start on
        lo = float(s["created_ts"] or 0) - 60
        return [c for c in found if c.at >= lo], [c for c in found if c.at < lo <= c.ct], ""

    def _line_of(self, s: dict, start: str, end: str) -> list:
        """What came to the checkout between two heads and may be the session's: its own line, and
        behind a merge only what names this sprint and was made in that time (a track that took
        main in and was then moved onto the merge has its own commits there)."""
        out = self.hist.chain(start, end, lambda c: self._name(c) == self.task)
        have, lo = {c.sha for c in out}, float(s["created_ts"] or 0) - 60
        out += [c for c in self.hist.between(start, end)
                if c.sha not in have and c.at >= lo and self._name(c) == self.task]
        return sorted(out, key=lambda c: (c.ct, c.at)) if len(out) > len(have) else out

    def _made_by(self, ranges: list) -> dict:
        """{(author time, subject): the session a commit belongs to}. One commit may lie in the
        ranges of several: a record that stayed open for hours holds those of the sessions after
        it, and after a rebase older ones show again. It is of the session that started last before
        the commit was made; of the first that has it when all of them started later."""
        has: dict = collections.defaultdict(list)
        for n, found in enumerate(ranges):
            for c in found:
                has[(c.at, c.subject)].append(n)
        out = {}
        for key, ns in has.items():
            before = [n for n in ns if float(self.sessions[n]["created_ts"] or 0) <= key[0] + 5]
            out[key] = before[-1] if before else ns[0]
        return out

    def grade(self) -> dict:
        """{"task_id", "rows": [...], "files": [...], ...}."""
        per, mine_all = [], []
        ranges = [self._range(s) for s in self.sessions]
        made_by = self._made_by([found for found, _, _ in ranges])
        for n, s in enumerate(self.sessions):
            found, older, lost = ranges[n]
            told = [(c, self.whose(c)) for c in found if made_by[(c.at, c.subject)] == n]
            mine = [c for c, w in told if not w]
            if not mine and not lost:
                lost = next((w for _, w in told if w not in ("", "other")), "")
                if not lost and any((c.at, c.subject) not in made_by and not self.whose(c) for c in older):
                    lost = "rewrote"
            mine_all += mine
            per.append((s, mine, lost))
        handed = self._handed([bool(mine) for _, mine, _ in per])
        rows = [self._row(s, n, mine, lost, handed) for n, (s, mine, lost) in enumerate(per)]
        own = [x for x in self.hist.owner.get(self.task) or () if not self.whose(self.hist.rows[x])]
        own += [c.sha for c in mine_all if len(c.parents) < 2]
        own += [x for x in self.result if self.hist.sprint_of(self.hist.rows[x].subject) == self.task
                and not self.whose(self.hist.rows[x])]
        kept = {(self.hist.rows[x].at, self.hist.rows[x].subject): x for x in reversed(own)}
        files = in_order(self.hist.files(kept.values()))
        return {"task_id": self.task, "completed_ts": self.done_ts,
                "track": self.rec.track_word(self.task), "approved_head": self.approved,
                "rows": rows, "files": files[:MAX_FILES], "files_total": len(files),
                "version": VERSION}

    def _row(self, s: dict, n: int, mine: list, lost: str, handed: list) -> dict:
        plain = [c for c in mine if len(c.parents) < 2]
        fates = [(c, *self.fate(c)) for c in plain or mine]
        kept = [x for x in fates if x[1] == "in"]
        h = handed[n]
        at_once, by = not h["why"], ""
        if lost:
            grade, why = "not_known", lost
        elif not mine:
            grade, why, at_once = "no_commit", "", None
        elif kept:
            grade, why = "accepted", ""
            if h["why"] and h["by"] == n:
                why = "same_session"
            elif h["why"]:
                grade, why = "repaired", h["why"]
                by = "" if h["by"] is None else self.sessions[h["by"]]["session_id"]
        elif any(x[1] == "?" for x in fates):
            grade, why = "not_known", next(x[3] for x in fates if x[1] == "?")
            if not plain:
                why = "only_merges"
        elif not plain:
            grade, why = "not_known", "only_merges"
        else:
            grade = "dropped"
            why = collections.Counter(x[3] for x in fates).most_common(1)[0][0]
        if grade in ("not_known", "dropped") and not h["why"]:
            at_once = None
        approved = next((x for x in (self.approved, self.rec.mapped(self.task, self.approved))
                         if x in self.hist.main), "")
        if not approved and self.approved in self.hist.rows:
            a = self.hist.rows[self.approved]
            approved = next(iter(self.hist.twins.get((a.at, a.subject)) or ()), "")
        return {"session_id": s["session_id"], "run_id": s["run_id"] or "", "phase": s["phase"] or "",
                "started_ts": s["created_ts"], "grade": grade, "why": why,
                "reason": WHY.get(why, ""), "at_once": at_once, "repaired_by": by,
                "made": len(mine), "in_result": len(kept),
                "commits": [[c.sha, main] for c, _, main, _ in fates[:MAX_COMMITS]],
                "approved_head": self.approved, "approved_main": approved,
                **({"start": s["start"]} if s["start"] else {})}


# ---- a sprint's files, for its summary -------------------------------------------------------------

_DOC_ENDS = (".md", ".txt", ".rst", ".pdf")
_DOC_DIRS = ("docs/", "doc/")


def _kind(path: str) -> int:
    """0 code and assets, 1 tests, 2 documents."""
    p = path.lower()
    if p.startswith(_DOC_DIRS) or p.endswith(_DOC_ENDS):
        return 2
    parts = p.replace("\\", "/").split("/")
    name = parts[-1]
    if any(x in ("test", "tests", "spec", "specs", "__tests__") for x in parts[:-1]) or \
            name.startswith("test_") or ".spec." in name or ".test." in name or "_test." in name:
        return 1
    return 0


def in_order(files: Iterable[str]) -> list:
    """Code first, then tests, then documents."""
    return sorted(dict.fromkeys(files), key=lambda p: (_kind(p), p))


def summary_files(store, P, t: dict, base: str, head: str) -> tuple:
    """(the sprint's own files of base..head in that order, a line that says what they are when
    they are not all of them). For the summary a coordinator writes at the close: the same rule
    as the grades, so a file another sprint, the coordinator or the owner changed is not in it."""
    tid = str(t.get("task_id") or "")
    try:
        changed = set(P.ws.changed_files(base, head))
        subjects, per = dict(P.ws.commits(base, head)), P.ws.commit_files(base, head)
    except Exception:                                             # noqa: BLE001
        return [], "git could not say which files the sprint changed"
    note = ""
    try:
        # its own list: the coordinator's commits, and what landed while it was open. Never another
        # sprint's list, which names this one's work when its track landed in that time
        skip = BK.commits(t) | BK.by_hand(t) | BK.cleared(store, P, t)
        known = {r["task_id"] for r in store.q("SELECT task_id FROM tasks WHERE project_id=?", (P.id,))}
        said = {_line(_js(r["detail"], {}).get("message")) for r in store.q(
            "SELECT detail FROM events WHERE project_id=? AND task_id=? AND kind='coordinator_commit'",
            (P.id, tid))}
        landed = BK._Range(store, P, t, base, head)._landed()
        prep = tuple(m for m in {str(r["message"] or "").strip() for r in store.q(
            "SELECT message FROM prep_queue WHERE project_id=? AND status='landed'", (P.id,))}
            if len(m) >= 12) if store.q("SELECT 1 FROM sqlite_master WHERE name='prep_queue'") else ()
        fn = getattr(P.ws, "operator_commits", None)
        chat = set(fn(base, head) or ()) if callable(fn) else set()

        def own(sha: str) -> bool:
            subject = subjects.get(sha, "")
            said_names = [n for n, _ in names(subject, known)]
            who = next((n for n in reversed(said_names) if n in known), "".join(said_names[-1:]))
            if sha in skip or _line(subject) in said:
                return False
            return who == tid if who else not (sha in chat or sha in landed or
                                               BK.prep_commit(subject, prep))
        files = {f for sha, fs in per if own(sha) for f in fs}
    except Exception:                                             # noqa: BLE001
        files = {f for sha, fs in per if tid in [n for n, _ in names(subjects.get(sha, ""))][-1:]
                 for f in fs}
        note = "only the files of commits that name this sprint"
    return in_order(files & changed), note


# ---- the coordinator's store ------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS session_grades (
  project_id TEXT, session_id TEXT, task_id TEXT, grade TEXT, why TEXT, data TEXT, ts REAL,
  PRIMARY KEY (project_id, session_id));
CREATE TABLE IF NOT EXISTS sprint_files (
  project_id TEXT, task_id TEXT, completed_ts REAL, track TEXT, version INTEGER, files TEXT,
  files_total INTEGER, approved_head TEXT, ts REAL, sent INTEGER DEFAULT 0,
  PRIMARY KEY (project_id, task_id));
"""
_LOCK = threading.Lock()


def migrate(store) -> None:
    with _LOCK:
        if not getattr(store, "_session_grades_ready", False):
            with store.tx():                  # executescript would commit what another thread writes
                for sql in SCHEMA.split(";"):
                    if sql.strip():
                        store.x(sql)
            store._session_grades_ready = True


def reader(path: str) -> Callable:
    """q(sql, args) on a database opened with mode=ro."""
    conn = sqlite3.connect(f"file:{urllib.parse.quote(os.path.abspath(path))}?mode=ro", uri=True,
                           timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row

    def q(sql: str, args: Iterable = ()) -> list:
        return [dict(r) for r in conn.execute(sql, tuple(args)).fetchall()]
    q.close = conn.close                                          # type: ignore[attr-defined]
    return q


def keep(store, project: str, got: dict) -> bool:
    """Write a graded sprint; True when it says something new. The same answer writes nothing."""
    migrate(store)
    rows = {r["session_id"]: r for r in got["rows"]}
    with store.tx():
        head = store.q("SELECT * FROM sprint_files WHERE project_id=? AND task_id=?",
                       (project, got["task_id"]))
        was = {r["session_id"]: _js(r["data"], {}) for r in store.q(
            "SELECT session_id, data FROM session_grades WHERE project_id=? AND task_id=?",
            (project, got["task_id"]))}
        files = json.dumps(got["files"])
        new = not head or was != json.loads(json.dumps(rows)) or head[0]["files"] != files \
            or head[0]["files_total"] != got["files_total"]
        if not new and (head[0]["completed_ts"], head[0]["track"], head[0]["version"]) == (
                got["completed_ts"], got["track"], got["version"]):
            return False
        now = time.time()
        for sid, r in rows.items():
            if was.get(sid) != json.loads(json.dumps(r)):
                store.x("INSERT OR REPLACE INTO session_grades (project_id, session_id, task_id, "
                        "grade, why, data, ts) VALUES (?,?,?,?,?,?,?)",
                        (project, sid, got["task_id"], r["grade"], r["why"], json.dumps(r), now))
        store.x("INSERT OR REPLACE INTO sprint_files (project_id, task_id, completed_ts, track, "
                "version, files, files_total, approved_head, ts, sent) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (project, got["task_id"], got["completed_ts"], got["track"], got["version"], files,
                 got["files_total"], got["approved_head"], now,
                 0 if new else int(head[0]["sent"] or 0)))
    return new


def _stored(q: Callable, project: str) -> dict:
    """{sprint: what it was graded as of}."""
    if not q("SELECT 1 FROM sqlite_master WHERE name='sprint_files'"):
        return {}
    return {r["task_id"]: (r["completed_ts"], r["track"], r["version"]) for r in q(
        "SELECT task_id, completed_ts, track, version FROM sprint_files WHERE project_id=?",
        (project,))}


def todo(rec: Records, since: float = 0) -> list:
    """The finished sprints that have no grades yet, or whose track went on since: [(sprint, when)].
    `since`: those that finished before it only when they were graded once."""
    have = _stored(rec.q, rec.project)
    return [(t, ts) for t, ts in rec.done()
            if have.get(t) != (ts, rec.track_word(t), VERSION) and (ts >= since or t in have)]


CHECKS_S = 120.0                  # the longest wait of a backfill for one run of checks


def busy(q: Callable, project: str) -> tuple:
    """What runs now that a backfill gives way to: ({a run of checks: its sprint}, the merge in
    words or "")."""
    runs = {r["run"]: r["task_id"] for r in q(
        "SELECT t.task_id, (SELECT MAX(id) FROM transitions m WHERE m.project_id=t.project_id AND "
        "m.task_id=t.task_id) AS run FROM tasks t WHERE t.project_id=? AND t.state=?",
        (project, S.VERIFYING))}
    if q("SELECT 1 FROM sqlite_master WHERE name='tracks'"):
        r = q("SELECT name FROM tracks WHERE project_id=? AND state='merging'", (project,))
        if r:
            return runs, f"track {r[0]['name']} is being merged"
    return runs, ""


def send(store, project: str, foundry, limit: int = 5) -> int:
    """Hand the router the sprints it does not have yet; how many it took. What it did not take
    stays and is sent again."""
    fn = getattr(foundry, "session_grades", None)
    if fn is None:
        return 0
    migrate(store)
    n = 0
    for r in store.q("SELECT * FROM sprint_files WHERE project_id=? AND sent=0 ORDER BY ts LIMIT ?",
                     (project, limit)):
        rows = [_js(x["data"], {}) for x in store.q(
            "SELECT data FROM session_grades WHERE project_id=? AND task_id=? ORDER BY session_id",
            (project, r["task_id"]))]
        took = 1
        try:
            fn({"project_id": project, "task_id": r["task_id"], "completed_ts": r["completed_ts"],
                "approved_head": r["approved_head"], "files": _js(r["files"], []),
                "files_total": r["files_total"], "rows": rows})
        except Exception as e:                                    # noqa: BLE001
            if not any(f"HTTP {x}" in str(e) for x in (400, 422)):
                raise                                   # not reached, or a router before this version
            took = 2                                    # it cannot take this one: the others go on
        store.x("UPDATE sprint_files SET sent=? WHERE project_id=? AND task_id=? AND ts=?",
                (took, project, r["task_id"], r["ts"]))
        n += took == 1
    return n


# ---- counting ----------------------------------------------------------------------------------------

def new_count() -> dict:
    return {"sprints": 0, "sessions": 0, "grades": {}, "why": {}, "dropped": [], "months": {},
            "problems": []}


def count(into: dict, got: dict, calls: Optional[set] = None) -> None:
    """Add a graded sprint to the counted report. `calls`: the sessions whose model calls are kept."""
    into["sprints"] += 1
    for r in got["rows"]:
        into["sessions"] += 1
        into["grades"][r["grade"]] = into["grades"].get(r["grade"], 0) + 1
        if r["why"]:
            k = f"{r['grade']}: {r['why']}"
            into["why"][k] = into["why"].get(k, 0) + 1
        if r["grade"] == "dropped" and len(into["dropped"]) < 500:
            into["dropped"].append({"task_id": got["task_id"], "session_id": r["session_id"],
                                    "why": r["why"], "commits": [c[0][:12] for c in r["commits"][:6]]})
        m = time.strftime("%Y-%m", time.gmtime(float(r["started_ts"] or 0)))
        x = into["months"].setdefault(m, {"sessions": 0, "asked": 0, "without_calls": 0})
        x["sessions"] += 1
        if calls is not None:
            x["asked"] += 1
            x["without_calls"] += r["session_id"] not in calls


class Job:
    """One pass over a project's finished sprints. `write` is None for a counted report."""

    PAUSE_S = 0.5

    def __init__(self, project: str, repo: str, branch: str, q: Callable, write=None,
                 again: bool = False, only: Iterable[str] = (), calls: Optional[Callable] = None,
                 log: Callable = lambda m: None, stop: Optional[threading.Event] = None,
                 pause: Optional[float] = None, tell: Callable = lambda st: None):
        self.project, self.q, self.write, self.log = project, q, write, log
        self.stop = stop or threading.Event()
        self.calls, self.tell = calls, tell
        self.pause = self.PAUSE_S if pause is None else pause
        self.rec = Records(q, project)
        self.hist = History(Git(repo), branch, self.rec.tasks)
        only = set(only)
        self.list = [x for x in (self.rec.done() if again or write is None else todo(self.rec))
                     if not only or x[0] in only]
        self.count = new_count()
        self.done = 0
        self.waited: set = set()

    def _wait(self) -> None:
        """A backfill gives way to a merge, and for a while to checks: once to each run of them,
        because with several lanes some sprint's checks nearly always run."""
        said, end = "", time.time() + CHECKS_S
        while not self.stop.is_set():
            runs, why = busy(self.q, self.project)
            if not why and runs:
                if time.time() >= end or not set(runs) - self.waited:
                    self.waited |= set(runs)
                    return
                why = f"the checks of {next(t for x, t in runs.items() if x not in self.waited)} run"
            if not why:
                return
            if why != said:
                self.log(f"waiting: {why}")
                said = why
            self.tell({"waiting": why})
            self.stop.wait(20)

    def run(self, each: Callable = lambda got: None) -> dict:
        for task, ts in self.list:
            if self.write is not None:
                self._wait()
            if self.stop.is_set():
                break
            try:
                got = Sprint(self.rec, self.hist, task, ts).grade()
            except GitGone:
                raise
            except Exception as e:                                # noqa: BLE001
                self.count["problems"].append(f"{task}: {type(e).__name__}: {e}"[:300])
                self.done += 1
                continue
            finally:
                self.hist.forget()
            known = self.calls([r["session_id"] for r in got["rows"]]) if self.calls else None
            count(self.count, got, known)
            each(got)
            if self.write is not None:
                self.write(got)
            self.done += 1
            self.tell({"waiting": ""})
            if self.write is not None and self.pause:
                self.stop.wait(self.pause)
        return self.count


def report_lines(c: dict, whole: int) -> list:
    """The counted report in words."""
    out = [f"{c['sprints']} of {whole} finished sprints, {c['sessions']} implementer sessions"]
    for g in GRADES:
        out.append(f"  {g:<10} {c['grades'].get(g, 0)}")
        for k, n in sorted(c["why"].items(), key=lambda x: -x[1]):
            grade, _, why = k.partition(": ")
            if grade == g:
                out.append(f"      {n:>5}  {WHY.get(why, why)}")
    out.append("sessions by month (UTC), and those whose model calls are not kept:")
    for m, x in sorted(c["months"].items()):
        out.append(f"  {m}  {x['sessions']:>5}  " + (
            "not asked" if not x["asked"] else f"{x['without_calls']} of {x['asked']}"))
    out.append(f"dropped, each by name ({len(c['dropped'])}):")
    out += [f"  {d['task_id']}  {d['session_id']}  {WHY.get(d['why'], d['why'])}  "
            f"{' '.join(d['commits'])}" for d in c["dropped"]]
    if c["problems"]:
        out.append(f"could not be graded ({len(c['problems'])}):")
        out += [f"  {p}" for p in c["problems"][:50]]
    return out


# ---- in the running coordinator -------------------------------------------------------------------------

EVERY_S = 60.0
AGAIN_S = 86400.0                 # how often a sprint whose track was given up is looked at again
BAD_S = 3600.0                    # when one that could not be graded is tried again
MOST = 20                         # sprints a pass
SINCE = "session_grades_since:"           # meta: when this coordinator began to grade by itself
MARK = "session_grades_run:"              # meta: the backfill that runs now, and how the last ended
STALE_S = 180.0
KINDS = ("grade_work",)
FEATURE = "grade_work"
OPS = ("count", "write", "stop")


def _state(c) -> dict:
    st = getattr(c, "_session_grades", None)
    if st is None:
        st = c._session_grades = {"at": {}, "jobs": {}, "live": {}, "seen": {}, "said": {},
                                  "looked": {}, "bad": {}}
    return st


def _run(store, project: str) -> dict:
    return _js(store.meta(MARK + project), {}) or {}


def claim(store, project: str, op: str, total: int, by: str, me: str) -> Optional[str]:
    """Start a pass unless one runs; why not, or None."""
    with store.tx():
        r = _run(store, project)
        if r.get("state") == "running" and time.time() - float(r.get("ts") or 0) < STALE_S:
            return f"a pass runs already ({r.get('done')} of {r.get('total')} sprints)"
        store.set_meta(MARK + project, json.dumps({
            "state": "running", "op": op, "by": by, "me": me, "total": total, "done": 0,
            "started": time.time(), "ts": time.time()}))
    return None


def progress(store, project: str, me: str, **kv) -> None:
    with store.tx():
        r = _run(store, project)
        if r.get("me") == me:
            store.set_meta(MARK + project, json.dumps({**r, **kv, "ts": time.time()}))


def start(c, P, op: str, by: str) -> str:
    """The page's button: a counted report or the backfill, in the background."""
    st = _state(c)
    if op == "stop":
        job = st["jobs"].get(P.id)
        if not job or not job["thread"].is_alive():
            raise ValueError("nothing runs here")
        job["stop"].set()
        return "stopping after this sprint; what is graded stays"
    if op not in OPS:
        raise ValueError(f"unknown op {op!r}")
    migrate(c.store)
    me = f"{os.getpid()}-{time.time():.3f}"
    why = claim(c.store, P.id, op, 0, by, me)
    if why:
        raise ValueError(why)
    stop = threading.Event()
    th = threading.Thread(target=_pass, args=(c, P, op, me, stop), daemon=True,
                          name=f"grade-work-{P.id}")
    st["jobs"][P.id] = {"thread": th, "stop": stop}
    th.start()
    return "counting the finished sprints" if op == "count" else "grading the finished sprints"


def _pass(c, P, op: str, me: str, stop: threading.Event) -> None:
    q = None
    try:
        q = reader(c.store.path)
        job = Job(P.id, P.profile.workspace, P.profile.branch, q, stop=stop, log=c.log,
                  write=(lambda got: keep(c.store, P.id, got)) if op == "write" else None,
                  calls=_router_calls(P),
                  tell=lambda kv: progress(c.store, P.id, me, done=job.done, total=len(job.list),
                                           counts=job.count, **kv))
        progress(c.store, P.id, me, total=len(job.list))
        job.run()
        progress(c.store, P.id, me, state="stopped" if stop.is_set() else "done", done=job.done,
                 total=len(job.list), counts=job.count, waiting="", ended=time.time())
    except Exception as e:                                        # noqa: BLE001
        progress(c.store, P.id, me, state="failed", error=f"{type(e).__name__}: {e}"[:300],
                 ended=time.time())
        c.log(f"{P.id}: grade-work failed: {type(e).__name__}: {e}")
    finally:
        if q is not None:
            q.close()


def _router_calls(P) -> Optional[Callable]:
    """Asks the router which of a sprint's sessions it holds model calls of. None once it cannot say."""
    fn = getattr(getattr(P, "foundry", None), "sessions_with_calls", None)
    if fn is None:
        return None
    gone = {"n": 0}

    def ask(ids: list) -> Optional[set]:
        if gone["n"] >= 3:
            return None
        try:
            return set(fn(P.id, ids))
        except Exception:                                         # noqa: BLE001
            gone["n"] += 1
            return None
    return ask


def tick(c, P) -> None:
    """Once a minute: grade the sprints that finished since this coordinator does it (those from
    before are the backfill's), look again at a sprint whose track went on, and send what waits.
    The work is done in a thread: git reads the whole branch once."""
    st, now = _state(c), time.time()
    if now - st["at"].setdefault(P.id, now) < EVERY_S:
        return
    st["at"][P.id] = now
    th = st["live"].get(P.id)
    if th is not None and th.is_alive():
        return
    migrate(c.store)
    since = c.store.meta(SINCE + P.id)
    if since is None:
        c.store.set_meta(SINCE + P.id, repr(now))
        since = now
    th = threading.Thread(target=_live, args=(c, P, float(since)), daemon=True,
                          name=f"session-grades-{P.id}")
    st["live"][P.id] = th
    th.start()


def _live(c, P, since: float) -> None:
    q, st = None, _state(c)
    try:
        q = reader(c.store.path)
        news, now, trouble = _news(q, P.id, since), time.time(), ""
        look = now - st["looked"].get(P.id, 0) >= AGAIN_S
        if news != st["seen"].get(P.id) or look or st["bad"].get(P.id):
            rec = Records(q, P.id)
            bad = st["bad"].setdefault(P.id, {})
            for k in [k for k, until in bad.items() if until <= now]:
                del bad[k]
            left = [x for x in todo(rec, since) if x not in bad]
            if look:
                st["looked"][P.id] = now
                left += [x for x in _given_up(rec, now) if x not in left and x not in bad]
            hist = None
            for task, ts in left[:MOST]:
                try:
                    hist = hist or History(Git(P.profile.workspace), P.profile.branch, rec.tasks)
                    keep(c.store, P.id, Sprint(rec, hist, task, ts).grade())
                except Exception as e:                            # noqa: BLE001
                    # one that cannot be graded holds up neither the others nor the sending
                    bad[(task, ts)] = now + BAD_S
                    trouble = trouble or f"{task}: {type(e).__name__}: {e}"[:300]
                finally:
                    if hist is not None:
                        hist.forget()
            if len(left) <= MOST:
                st["seen"][P.id] = news
        send(c.store, P.id, getattr(P, "foundry", None))
        _tell(c, st, P.id, trouble)
    except Exception as e:                                        # noqa: BLE001
        _tell(c, st, P.id, f"{type(e).__name__}: {e}"[:300])
    finally:
        if q is not None:
            q.close()


def _tell(c, st: dict, project: str, trouble: str) -> None:
    """The same trouble is told once."""
    if trouble and st["said"].get(project) != trouble:
        c.log(f"{project}: session grades: {trouble}")
    if trouble or not st["bad"].get(project):
        st["said"][project] = trouble


def _given_up(rec: Records, now: float) -> list:
    """The sprints of the last weeks whose track was given up: its work may be put on main by hand
    later, and nothing on record says so."""
    if "session_grades" not in rec.tables:
        return []
    had = {r["task_id"] for r in rec.q("SELECT DISTINCT task_id FROM session_grades WHERE "
                                       "project_id=? AND why='track_given_up'", (rec.project,))}
    return [(t, ts) for t, ts in rec.done() if t in had and ts >= now - 60 * 86400]


def _news(q: Callable, project: str, since: float) -> tuple:
    """What changes when a sprint finishes or a track goes on (two small reads)."""
    return (tuple((r["task_id"], r["updated_ts"]) for r in q(
        "SELECT task_id, updated_ts FROM tasks WHERE project_id=? AND state=? AND updated_ts>=? "
        "ORDER BY task_id", (project, S.COMPLETE, since))),
        tuple((r["name"], r["state"], bool(_js(r["data"], {}).get("delivered"))) for r in q(
            "SELECT name, state, data FROM tracks WHERE project_id=? ORDER BY name", (project,))))


def status(c) -> dict:
    """{project: the last pass} for the heartbeat."""
    out = {}
    for pid in c.projects:
        r = _run(c.store, pid)
        if r:
            if r.get("state") == "running" and time.time() - float(r.get("ts") or 0) > STALE_S:
                r = {**r, "state": "stopped"}
            counts = dict(r.get("counts") or {})
            counts["dropped"] = (counts.get("dropped") or [])[:60]
            counts["problems"] = (counts.get("problems") or [])[:20]
            out[pid] = {**{k: v for k, v in r.items() if k != "me"}, "counts": counts}
    return out


# ---- python -m foundry_coordinator grade-work --------------------------------------------------------------

def add_parser(sub) -> None:
    p = sub.add_parser("grade-work", help="what became of each session of the finished sprints: "
                                          "a counted report; with --write, the grades themselves")
    p.add_argument("project")
    p.add_argument("--write", action="store_true",
                   help="keep the grades (one sprint at a time; waits while checks or a merge run; "
                        "Ctrl+C stops it, the next run goes on). Without it nothing is written and "
                        "the database is opened read-only")
    p.add_argument("--again", action="store_true", help="with --write: also the sprints graded before")
    p.add_argument("--sprint", action="append", default=[], help="only this sprint (repeatable)")
    p.add_argument("--repo", default="", help="the game's checkout (default: the project's workspace)")
    p.add_argument("--branch", default="", help="its main branch (default: the profile's)")
    p.add_argument("--calls-from", default="", metavar="DIR",
                   help="a prepared training store on this machine: counts the sessions whose model "
                        "calls are not in it (read-only)")
    p.add_argument("--rows", default="", metavar="FILE", help="also write every row to this file (JSON lines)")


def _store_calls(folder: str, project: str) -> Callable:
    q = reader(os.path.join(folder, "normalized.sqlite"))

    def ask(ids: list) -> set:
        out: set = set()
        for i in range(0, len(ids), 200):
            part = ids[i:i + 200]
            out |= {r["session_id"] for r in q(
                "SELECT DISTINCT session_id FROM events WHERE project_id=? AND event_type='model_call' "
                "AND deleted=0 AND session_id IN (%s)" % ",".join("?" * len(part)), (project, *part))}
        return out
    return ask


def _branch(path: str) -> str:
    """The main branch a project's profile names."""
    if not path or not os.path.isfile(path):
        return ""
    import tomllib
    with open(path, "rb") as f:
        return str((tomllib.load(f).get("workspace") or {}).get("branch") or "main")


def command(a, state_dir: str, say: Callable = print) -> int:
    path = os.path.join(state_dir, "coordinator.sqlite")
    if not os.path.isfile(path):
        say(f"error: no coordinator database at {path}")
        return 2
    q = reader(path)
    row = q("SELECT workspace, profile_path FROM projects WHERE project_id=?", (a.project,))
    if not row:
        say(f"error: unknown project {a.project!r}")
        return 2
    store = out = None
    me = f"{os.getpid()}-{time.time():.3f}"
    stop = threading.Event()
    try:
        if a.write:
            from .store import Store
            store = Store(path)
            migrate(store)
        if a.rows:
            out = open(a.rows, "w", encoding="utf-8", newline="\n")
        repo = a.repo or row[0]["workspace"] or ""
        job = Job(a.project, repo, a.branch or _branch(row[0]["profile_path"]) or "main", q, stop=stop,
                  again=a.again, only=a.sprint, log=lambda m: say(m),
                  write=(lambda got: keep(store, a.project, got)) if store else None,
                  calls=_store_calls(a.calls_from, a.project) if a.calls_from else None,
                  tell=lambda kv: store and progress(store, a.project, me, done=job.done,
                                                     total=len(job.list), counts=job.count, **kv))
        if store:
            why = claim(store, a.project, "write", len(job.list), "command line", me)
            if why:
                say(f"error: {why}")
                return 2
        shown = [time.time()]

        def each(got: dict) -> None:
            if out:
                for r in got["rows"]:
                    out.write(json.dumps({"task_id": got["task_id"], **r}) + "\n")
            if time.time() - shown[0] >= 30:
                shown[0] = time.time()
                say(f"  {job.done} of {len(job.list)} sprints")
        try:
            job.run(each)
        except KeyboardInterrupt:
            stop.set()
            say("stopped; what is graded stays, the same command goes on")
        for line in report_lines(job.count, len(job.list)):
            say(line)
        if store:
            progress(store, a.project, me, state="stopped" if stop.is_set() else "done", done=job.done,
                     total=len(job.list), counts=job.count, waiting="", ended=time.time())
            say("kept; the running coordinator sends them to the router")
        else:
            say("nothing was written (--write keeps the grades)")
        return 1 if job.count["problems"] else 0
    except (GitGone, sqlite3.Error, OSError) as e:
        if store:
            progress(store, a.project, me, state="failed", error=str(e)[:300], ended=time.time())
        say(f"error: {e}")
        return 2
    finally:
        q.close()
        if out:
            out.close()
