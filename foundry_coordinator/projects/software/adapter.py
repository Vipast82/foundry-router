"""The adapter of a project that is not a game (v0.181.432): a repository with code and tests of
its own. The tasks come from a file in the repository and the checks are the profile's
[[verify.checks]], as for every project on the generic adapter; what differs is where and how the
checks run, because they run code a model has just written.

- **The place.** A copy of exactly the commit, in the coordinator's folder (place.py). Switch:
  `[software] fresh_copy`.
- **What a check sees.** A short list of variables, a home and a temp folder of its own. No key and
  no variable of Foundry's. No input; a time limit; its whole process tree ends with it; only part
  of a very long output is kept.
- **What judges the sprint.** The commands come from the project's settings. What they run can be in
  the repository (judges.py): those files, and acceptance tests that were there before the sprint,
  may not be changed by it unless its entry said so. A change is a failed check.
- **Studio** is not part of such a project: its tools are denied to every session.

It is not a locked box: a check runs as the same user as the coordinator, with the network, and
tests share a process with the code they test. The review reads what a check cannot judge.
docs/OTHER_PROJECTS.md says this to the owner.

Chosen by `[adapter] module`, together with a [software] table. A coordinator that is older than
this file cannot load such a project and leaves it out, which is meant: it would run the checks
with everything it has in its own environment.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import threading
import subprocess
import time
from typing import Optional

from foundry_automation import project_kind as PK
from foundry_automation import role_rules as RR
from foundry_automation.role_rules import EDIT_PERMS, STUDIO_TOOLS, norm_path

from ...adapters import git as G
from ...adapters.base import FAIL, PASS, UNKNOWN, TaskSpec, VerificationResult, evidence_dir
from ...adapters.project import AdapterError, GenericAdapter
from ...adapters.verify_cmd import _judge, _res
from ... import procjob
from . import judges as J
from . import packages as PKG
from . import place as PL

TASK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
NAMED_MAX = 12
_REFUSED_LOCK = threading.Lock()
APPROVED = "approved_checks"         # the task's record: `changes_checks` as it was approved
MERGED = "merged_sprints"            # spec.data: the sprints of a track whose merge is judged
# beside the locked files: what the review should look at with its own eyes when a sprint touched it
HOOK_FILES = (".pre-commit-config.yaml", ".pre-commit-config.yml", "lefthook.yml", ".husky/",
              ".githooks/", ".gitattributes")


def plan_of(spec: TaskSpec) -> set:
    """The files of a task entry's `changes_checks`, as plain paths."""
    v = spec.data.get(J.PLAN_KEY)
    return {J.plain(x) for x in v if isinstance(x, str)} if isinstance(v, list) else set()


class Tree:
    """The files of one commit. What cannot be read raises GitError: nobody may take "git did not
    answer" for "nothing is there"."""

    def __init__(self, ws: G.Workspace, rev: str):
        self.ws, self.rev, self.links, self.files = ws, rev, {}, {}
        for row in ws.run("ls-tree", "-r", "-z", "--full-tree", rev).split("\0"):
            meta, _, path = row.partition("\t")
            if path:
                self.files[path] = path
                self.files.setdefault(J.plain(path), path)       # as Windows finds it
                if meta.startswith("120000"):
                    self.links[path] = ""

    def find(self, path: str) -> str:
        return self.files.get(path) or self.files.get(J.plain(path)) or ""

    def text(self, path: str) -> str:
        """"" when it is not there; of a link, where it leads."""
        p = self.find(path)
        return self.ws.run("show", f"{self.rev}:{p}") if p else ""

    def read(self, path: str) -> Optional[str]:
        """For the lists of pip: a link reads as a list that includes what it leads to."""
        p = self.find(path)
        if not p:
            up = path.split("/")
            if any(self.find("/".join(up[:i])) in self.links for i in range(1, len(up))):
                raise ValueError(f"{path} is reached through a folder that is a link")
            return None
        return f"-r {self.text(p)}" if p in self.links else self.text(p)

    def led_to(self, changed: set) -> list:
        """The links whose file is one of `changed`: what they give changed too."""
        out = []
        for p in self.links:
            to = posixpath.normpath(posixpath.join(posixpath.dirname(p), self.text(p)))
            if any(x == to or x.startswith(to + "/") for x in changed):
                out.append(p)
        return out


class SoftwareAdapter(GenericAdapter):
    AGENT_PREFIX = ""                   # plain agent names
    WANTS_BASE = True                   # the engine puts the sprint's first commit into spec.data

    def __init__(self, profile, state_dir: str):
        super().__init__(profile, state_dir)
        # the engine's record of what an entry's `changes_checks` was when the sprint was approved:
        # f(task id) -> a list of paths. None: no engine (a test, a tool), the sprint's start counts.
        self.approved_checks = None
        root = os.path.normcase(os.path.abspath(profile.workspace))
        G.HOOKS_OFF[root] = lambda: self.cfg()["git_hooks"] == "off"

    def cfg(self) -> dict:
        """[software] as it is now (a deploy changes the profile in place)."""
        return PK.settings(self.p)

    def _ws(self) -> G.Workspace:
        return G.Workspace(self.p.workspace)

    def _acceptance(self, task_id: str = "") -> str:
        d = self.cfg()["acceptance_dir"].replace("\\", "/").strip("/") + "/"
        return d + (task_id + "/" if task_id else "")

    # -- before a sprint ---------------------------------------------------------------

    def preflight_task(self, spec: TaskSpec) -> Optional[str]:
        if not TASK_ID.match(spec.task_id):
            return (f"the sprint's id {spec.task_id!r} cannot be a folder's name or part of a command: "
                    "letters, digits, . _ - only, at most 64")
        if not any(c.required and c.phase == "verify" for c in self.p.checks):
            return ("the project has no required check: add one under Verification checks, so that "
                    "something says when a sprint is done")
        v = spec.data.get(J.PLAN_KEY)
        if v is not None and not (isinstance(v, list) and all(isinstance(x, str) for x in v)):
            return f"{J.PLAN_KEY} of {spec.task_id} must be a list of files"
        more = sorted(x for x in v or [] if J.plain(x) not in {J.plain(s) for s in spec.scope})
        if more:
            return f"{J.PLAN_KEY} names {', '.join(more)}, which the sprint's own file list does not"
        again = ("Then cancel the sprint and put it back on the queue: what it may change is fixed when it "
                 "is approved")
        try:
            shut = sorted(x for x in spec.scope if J.plain(x) not in plan_of(spec) and self._shut(x))
        except (G.GitError, ValueError) as e:
            return f"which files decide how the checks run could not be read: {e}"[:600]
        if shut:
            return (f"this sprint's file list has {', '.join(shut[:NAMED_MAX])}, which decides how the checks run, so "
                    f"the sprint would be sent back every time. If it has to change that, add \"{J.PLAN_KEY}\": "
                    f"{json.dumps(shut[:NAMED_MAX])} to its entry in {self.p.tasks.get('file') or 'the task file'} and "
                    f"commit; if not, take it out of \"scope\". {again}")
        late = plan_of(spec) - self._allowed(spec)
        if late:
            return (f"{J.PLAN_KEY} names {', '.join(sorted(late))}, and the committed entry did not when this "
                    f"sprint was approved, so that does not count. Look at the entry and commit it. {again}")
        if str(getattr(self.p, "__dict__", {}).get("lane_host") or ""):
            return "the checks of a project that is not a game do not run on a slot yet"
        return super().preflight_task(spec)

    def _now(self) -> Tree:
        """The files a sprint starts from today."""
        return Tree(self._ws(), "HEAD")

    def _shut(self, path: str) -> bool:
        """A file that no sprint may change without `changes_checks`, whatever it changes in it."""
        name = J.plain(path).rsplit("/", 1)[-1]
        if name in J.PARTS or set("*?[") & set(path):
            return False
        return J.is_one(path, self.cfg()["locked_files"]) or J.plain(path) in self._named([self._now()])[0]

    def at_approval(self, task_id: str) -> dict:
        """What the engine keeps with a sprint when it is approved: the files its committed entry
        allows it to change although they decide how the checks run."""
        try:
            s = self.describe_at(task_id, "HEAD", self._ws())
        except Exception:                                         # noqa: BLE001 (not committed yet)
            return {APPROVED: []}
        return {APPROVED: sorted(plan_of(s)) if s.data.get("spec_source") == "revision" else []}

    def _allowed(self, spec: TaskSpec) -> set:
        """The entry's `changes_checks`, as far as it was there when the sprint was approved."""
        if self.approved_checks is None:
            return plan_of(spec)
        return plan_of(spec) & {J.plain(str(x)) for x in self.approved_checks(spec.task_id) or []}

    def grant_scope(self, spec: TaskSpec, path: str, reason: str) -> str:
        # the coordinator commits the whole task file: nothing a session left in it may ride along
        rel = self.p.tasks.get("file") or ""
        if rel and self._ws().run("status", "--porcelain", "--", rel, check=False).strip():
            raise AdapterError(f"{rel} has changes that are not committed: no file is added to a "
                               "sprint while it does")
        # a yes that could not count: the sprint would be sent back for using it
        there = J.is_one(path, [self._acceptance()]) and bool(self._ws().blob_at("HEAD", path))
        try:
            shut = there or self._shut(path)
        except (G.GitError, ValueError) as e:
            raise AdapterError(f"which files decide how the checks run could not be read: {e}"[:600]) from None
        if shut:
            raise AdapterError(f"{path} decides whether this sprint is done, and a sprint that is running gets "
                               f"no leave to change it. Change it yourself between two sprints, or name it under "
                               f"{J.PLAN_KEY} in the sprint's entry before it is approved")
        return super().grant_scope(spec, path, reason)

    # -- a session's rules -------------------------------------------------------------

    def session_permissions(self, spec: TaskSpec, phase: str) -> list[dict]:
        rules = super().session_permissions(spec, phase)
        rules += [{"permission": t, "pattern": "*", "action": "deny"} for t in STUDIO_TOOLS]
        root = norm_path(str(self.p.workspace)).rstrip("/")
        pats: list = []
        for x in self.cfg()["locked_files"]:
            if x.casefold() in J.PARTS:
                continue                # dependencies are ordinary work: verify() looks at the rest
            q = norm_path(x).replace("**", "*")
            q = q + "*" if q.endswith("/") else q
            pats += [q, f"*/{q}"] if "/" not in q.rstrip("*") else [q, f"{root}/{q}"]
        if spec is not None and TASK_ID.match(spec.task_id):
            # those that were there when the sprint started, not the ones its first session wrote
            try:
                there = self._ws().ls_tree_at(spec.data.get("sprint_base") or "HEAD",
                                              self._acceptance(spec.task_id))
            except G.GitError:
                there = []
            for rel, _ in there[:200]:
                pats += [rel, f"{root}/{rel}"]
        # the edit tools only: a session also has a shell, so verify() looks at what it left
        denies = [{"permission": perm, "pattern": pat, "action": "deny"}
                  for pat in dict.fromkeys(pats) for perm in EDIT_PERMS + ("write",)]
        # the files its entry may change, where it could write them before these denies
        may = self._allowed(spec) if spec is not None else set()
        planned = [x for x in spec.scope if J.plain(x) in may] if spec is not None else []
        allows = [{"permission": perm, "pattern": pat, "action": "allow"}
                  for x in planned for perm in EDIT_PERMS + ("write",)
                  if RR.decide(rules, perm, x)[0] == "allow" for pat in (x, f"{root}/{x}")]
        return rules + denies + allows

    # -- checks first (checks_first.py asks) -------------------------------------------

    def checks_files(self, spec: TaskSpec) -> list:
        return [self._acceptance() + "{task}/**"]

    def checks_red_first(self, spec: TaskSpec, base: str, head: str, files: list) -> list:
        """`[automation] checks_first_command` on the new checks, in the same place and with the same
        narrow view as every check. It must fail before anything is built."""
        from ...automation import get
        try:
            cmd = [str(x) for x in (get(self.p, "checks_first_command") or [])]
        except (KeyError, TypeError):
            cmd = []
        name = "software.checks_first"
        if not cmd:
            return [VerificationResult(name, UNKNOWN, False, "", "no command is set for it "
                                       "(automation.checks_first_command)", head)]
        rows, may_run = self._refusal(spec, "checks_first", head, base)
        if not may_run:
            # a change that is refused goes back to the session; what could not be read is not its fault
            return [r.detail if r.result == FAIL else r for r in rows]
        try:
            with self._place(head) as pl:
                py, _ = self._python(pl, spec, head, base)
                rc, out, _cut = self._run(pl, cmd, py, spec, head, base, 900)
        except (PL.PlaceError, PL.SetupFailed, G.GitError, OSError, subprocess.SubprocessError,
                KeyError, ValueError, IndexError) as e:
            return [VerificationResult(name, UNKNOWN, False, "", f"{type(e).__name__}: {e}"[:400], head)]
        if rc:
            return []
        tail = " | ".join(out.strip().splitlines()[-3:])
        return [f"the new checks pass before anything is built, so they prove nothing of this sprint: {tail}"]

    # -- the checks --------------------------------------------------------------------

    def _place(self, revision: str) -> PL.Place:
        return PL.Place(self.state_dir, self.p.workspace, revision, bool(self.cfg()["fresh_copy"]))

    def _subs(self, pl, python: str, spec: TaskSpec, sha: str, base: str) -> dict:
        import sys
        return {"task": spec.task_id, "sha": sha, "base": base or "", "workspace": pl.tree,
                "python": python or sys.executable}

    def _run(self, pl, command: list, python: str, spec: TaskSpec, sha: str, base: str,
             timeout: float) -> tuple:
        """(exit code, output, cut) of one command in the place."""
        c = self.cfg()
        env = PL.seen_env(pl.home, pl.tmp, c["check_env"], self.p.key_names(), python)
        cmd = [str(x).format(**self._subs(pl, python, spec, sha, base)) for x in command]
        cmd[0] = PL.program(cmd[0], env, pl.tree)
        return procjob.run_bounded(cmd, cwd=pl.tree, env=env, timeout=timeout,
                                   keep_bytes=c["output_max_kb"] * 1024)

    def _python(self, pl, spec: TaskSpec, sha: str, base: str) -> tuple:
        """(the Python the checks use, what was done); "" = the coordinator's. Runs the setup."""
        c = self.cfg()

        def run(command: list, python: str) -> tuple:
            try:
                rc, out, _ = self._run(pl, command, python, spec, sha, base, c["setup_timeout_seconds"])
            except subprocess.TimeoutExpired as e:
                raise PL.SetupFailed(f"the setup did not end within {c['setup_timeout_seconds']} seconds",
                                     str(e.output or "")) from None
            except FileNotFoundError as e:
                raise PL.SetupFailed(f"the setup's program was not found: {e}", ours=True) from None
            return rc, out
        if c["env"] == "python":
            return PL.python_env(self.state_dir, self.p.id, pl, c["setup_command"], c["setup_files"], run)
        if c["setup_command"]:
            rc, out = run(c["setup_command"], "")
            if rc:
                raise PL.SetupFailed(f"the setup command ended with exit code {rc}", out)
            return "", "the setup command ran"
        return "", ""

    def verify(self, spec: TaskSpec, phase: str, revision: str, base: str) -> list:
        if str(getattr(self.p, "__dict__", {}).get("lane_host") or ""):
            return [VerificationResult("software.place", UNKNOWN, True, "", "the checkout is on a slot: "
                                       "these checks run on the workstation only", revision)]
        # first of all, in every phase: a refused change is never fetched, installed or run
        rows, may_run = self._refusal(spec, phase, revision, base)
        if not may_run:
            return rows
        checks = [c for c in self.p.checks if c.phase == phase]
        if phase == "verify" and not any(c.required for c in checks):
            # refused before a start; the settings can change while a sprint runs
            rows.append(VerificationResult("software.checks", UNKNOWN, True, "", "the project has no required "
                                           "check any more: nothing says whether this sprint is done. Add one "
                                           "under Verification checks", revision))
        if not checks:
            return rows
        t0 = time.time()

        def row(name, result, detail, evidence=""):
            return VerificationResult(name, result, True, evidence, detail[:3000], revision,
                                      time.time(), int((time.time() - t0) * 1000))
        try:
            with self._place(revision) as pl:
                try:
                    python, did = self._python(pl, spec, revision, base)
                except PL.SetupFailed as e:
                    c = self.cfg()
                    touched = [] if e.ours else self._touched(base, revision, [
                        *c["setup_files"], *PL.setup_inputs(pl.tree, c["setup_command"], c["setup_files"])])
                    tail = "\n".join(e.output.strip().splitlines()[-25:])
                    log = self._log(spec, revision, "software.setup", e.output)
                    return rows + [row("software.setup", FAIL if touched else UNKNOWN, f"{e}" + (
                        f"; this sprint changed {', '.join(touched)}" if touched else
                        "; no file it reads was changed by this sprint") + f"\n{tail}", log)]
                if did:
                    rows.append(row("software.setup", PASS, did))
                for c in checks:
                    rows.append(self._check(c, pl, python, spec, revision, base))
        except (PL.PlaceError, OSError) as e:
            rows.append(row("software.place", UNKNOWN, f"the checks did not run: {e}"))
        return rows

    def _log(self, spec: TaskSpec, sha: str, name: str, text: str) -> str:
        path = os.path.join(evidence_dir(self.state_dir, self.p.id, spec.task_id, sha), name + ".log")
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path

    def _check(self, check, pl, python: str, spec: TaskSpec, sha: str, base: str) -> VerificationResult:
        """One check, judged by the same rules as every project's (verify_cmd)."""
        log = os.path.join(evidence_dir(self.state_dir, self.p.id, spec.task_id, sha),
                           re.sub(r"[^\w.-]", "_", check.name) + ".log")
        subs, t0 = self._subs(pl, python, spec, sha, base), time.time()
        cmd = [c.format(**subs) for c in check.command]
        try:
            code, output, cut = self._run(pl, check.command, python, spec, sha, base, check.timeout_seconds)
        except FileNotFoundError as e:
            return _res(check, UNKNOWN, log, f"command not found: {e}", sha, t0, "")
        except subprocess.TimeoutExpired as e:
            out = str(e.output or "")
            self._log(spec, sha, os.path.basename(log)[:-4], out)
            tail = "\n".join(out.strip().splitlines()[-15:])
            return _res(check, UNKNOWN, log, f"timed out after {check.timeout_seconds}s\n{tail}", sha, t0, out)
        ev_ok = True
        if check.evidence:
            ev_ok = os.path.exists(os.path.join(pl.tree, check.evidence.format(**subs)))
        got = _judge(check, cmd, pl.tree, sha, subs, output, code, log, t0, ev_ok)
        if cut and check.fail_regex and got.result == PASS:
            return _res(check, FAIL, log, f"the output is longer than {self.cfg()['output_max_kb']} KB, so "
                        "the part that was left out could not be searched for the lines that mean a "
                        "failure: make the check print less\n" + got.detail, sha, t0, output)
        return got

    # -- what judges the sprint ----------------------------------------------------------

    def _names(self, base: str, head: str) -> list:
        """[(status, path)] of what changed between two commits."""
        if not base or base == head:
            return []
        part = self._ws().run("diff", "--name-status", "--no-renames", "-z", f"{base}..{head}",
                              "--").split("\0")
        return [(part[i][:1], part[i + 1]) for i in range(0, len(part) - 1, 2)]

    def _touched(self, base: str, head: str, files: list) -> list:
        want = {f.replace("\\", "/").casefold() for f in files}
        try:
            return [p for _, p in self._names(base, head) if p.casefold() in want]
        except G.GitError:
            return []

    def merge_spec(self, sprints: list) -> TaskSpec:
        """What a track's merge is judged by: its last sprint, and what every one of them may change."""
        spec = self.describe(sprints[-1])
        spec.data[MERGED] = [str(s) for s in sprints]
        return spec

    def _planned(self, spec: TaskSpec, base: str) -> set:
        """The judges the sprint's entry named under `changes_checks` when it was approved, and still
        when it started (a merge: the entries of all its sprints, as the main branch had them). A line
        that came later does not count, whoever wrote it and whatever files were granted since."""
        out: set = set()
        for tid in spec.data.get(MERGED) or [spec.task_id]:
            try:
                s = self.describe_at(tid, base, self._ws())
            except Exception:                                     # noqa: BLE001 (not in the list yet)
                continue
            if s.data.get("spec_source") == "revision":
                out |= self._allowed(s)
        return out

    def _own_base(self, base: str, head: str) -> str:
        """Where the sprint's own changes start. On a track that took the main branch in, that is the
        newest commit of the main branch it has (tracks/manager.py effective_base)."""
        if not getattr(self.p, "__dict__", {}).get("track") or not base:
            return base
        ws = self._ws()
        newest = ws.run("merge-base", head, f"refs/heads/{self.p.branch or 'main'}", check=False).strip()
        return newest if newest and newest not in (base, head) and ws.is_ancestor(base, newest) else base

    def _named(self, trees: list) -> tuple:
        """(files the commands run or take settings from, files they only read, pip's lists), in any
        of these commits. What the setup installs from is no program: that is asked separately."""
        c, commands = self.cfg(), self._commands()
        runs, reads = J.named_files(commands, [t.text("package.json") for t in trees])
        lists = {J.plain(f) for t in trees for f in PKG.pip_lists(t.read, commands, c["setup_files"])}
        free = lists | {J.plain(f) for f in c["setup_files"]}
        return runs - free, reads - free, lists

    def _commands(self) -> list:
        from ...automation import get
        try:
            first = [str(x) for x in (get(self.p, "checks_first_command") or [])]
        except (KeyError, TypeError):
            first = []
        return [*(c.command for c in self.p.checks), self.cfg()["setup_command"], first]

    def _judges_changed(self, names: list, head: Tree, base: Tree) -> tuple:
        """([(how, path, what changed)] of the files that decide, the files that only say what gets
        installed or what a command works on: for the review)."""
        c, acc = self.cfg(), self._acceptance()
        runs, reads, lists = self._named([base, head])
        commands, out, rest = self._commands(), [], []
        itself = PKG.installs_itself(commands, [
            x for t in (base, head) for p in lists for x in PKG.unusual_lines(p, t.read(p) or "")])
        for st, p in names:
            full = J.plain(p)
            name = full.rsplit("/", 1)[-1]
            locked = J.is_one(p, c["locked_files"]) or full in runs
            by_part = name in J.PARTS and (locked or name == "pipfile")
            if by_part or full in lists or name in PKG.LOCKS | PKG.NPM_LOCKS and not locked:
                as_list = full in lists and not by_part
                was, now = ("" if gone else (t.read(p) or "") if as_list else t.text(p)
                            for t, gone in ((base, st == "A"), (head, st == "D")))
                if as_list:
                    had = PKG.included(p, was)
                    what = J.list_changes(p, was, now) + [
                        f"it reads {f}, which is not in the commit" for f in PKG.included(p, now)
                        if f not in had and not head.find(f) and not f.startswith(("../", "/"))]
                else:
                    what = ["it is a link to another file"] if p in head.links else \
                        J.part_changes(name, was, now, itself) if by_part else \
                        PKG.lock_changes(name, was, now) if st != "D" else []
                if what:
                    out.append((st, p, what))
            elif locked or J.is_one(p, [acc]) and st != "A":
                out.append((st, p, []))
            elif full in reads and not J.is_one(p, [acc]):
                rest.append(p)
        return out, rest

    def _judged(self, spec: TaskSpec, head: str, base: str) -> list:
        """The rows about the files that decide whether this sprint is done."""
        c = self.cfg()

        def not_read(name: str, what: str) -> VerificationResult:
            return VerificationResult(name, UNKNOWN, True, "", what[:600], head, time.time())
        if not base:
            return [not_read("software.locked_files", "the commit this sprint started at is not known, so nobody "
                             "can say what it changed")]
        try:
            base = self._own_base(base, head)
            names = self._names(base, head)
            trees = (Tree(self._ws(), head), Tree(self._ws(), base)) if names else ()
            if names:
                mine = {p for _, p in names}
                names += [("M", p) for p in trees[0].led_to(mine) if p not in mine]
            changed, rest = self._judges_changed(names, *trees) if names else ([], [])
            left, back = self._left_over(head, base, {p for _, p in names})
            changed = [x for x in changed if x[1] not in back]
        except (G.GitError, ValueError, RecursionError) as e:
            return [not_read("software.locked_files", f"what this sprint changed could not be read: {e}")]
        planned = self._planned(spec, base) if changed or left else set()
        bad = [x for x in changed if J.plain(x[1]) not in planned]
        # a sprint that may keep such a change does: from then on it is nobody's refused change
        self._refused_note(spec.task_id, base, head, [p for _, p, _ in bad],
                           [x for x in left if J.plain(x[0]) in planned])
        left = [x for x in left if J.plain(x[0]) not in planned]
        if left and not bad:
            return [not_read("software.locked_files", "the commit still holds a change that was refused in an "
                             "earlier sprint: " + ", ".join(f"{x[0]} ({x[2]})" for x in left[:NAMED_MAX])
                             + f". Take it back; or, to keep it, name the file under {J.PLAN_KEY} (and scope) in "
                               "the entry of the next sprint before it is approved")]
        said = {"A": "added", "D": "removed"}
        out = [VerificationResult(
            "software.locked_files", FAIL if bad else PASS, True, f"git {base[:12]}..{head[:12]}",
            ("these files decide whether a sprint is done, and this sprint may not change that: "
             + "; ".join(f"{p} ({'; '.join(what[:4]) or said.get(st, 'changed')})"
                         for st, p, what in bad[:NAMED_MAX])
             + (f" and {len(bad) - NAMED_MAX} more" if len(bad) > NAMED_MAX else "")
             + f". Put them back as they were (git checkout {base[:12]} -- <file>, or remove what you "
               "added). If the sprint cannot be done without it, end with BLOCKED and say why: its entry "
               f"in the task file has to name the file under {J.PLAN_KEY} before it is approved") if bad
            else "what decides how the checks run is as it was, or as this sprint's entry allows", head,
            time.time())]
        if c["acceptance"] != "off" and not spec.allow_no_change:
            own = self._acceptance(spec.task_id)
            try:
                got = [p for p, _ in self._ws().ls_tree_at(head, own)]
            except G.GitError:
                got = []
            must = c["acceptance"] == "require"
            out.append(VerificationResult(
                "software.acceptance", PASS if got else FAIL, must, f"git {head[:12]}",
                f"{len(got)} file(s) in {own}" if got else
                f"this sprint has no acceptance tests of its own in {own}"
                + ("" if must else " (reported only)"), head, time.time()))
        try:
            out += self._for_the_review(names, c, head, base, [x for x in changed if x not in bad], rest, trees)
        except (G.GitError, ValueError, RecursionError) as e:
            out.append(not_read("software.for_the_review", f"what the review has to be told could not be read: {e}"))
        return out

    # a refused change stays in the history when its sprint is cancelled. The next sprint starts on
    # top of it and did not change that file, so nothing else would stop its installation.

    def _refused_file(self) -> str:
        return os.path.join(self.state_dir, "refused", self.p.id + ".json")

    def _refused(self) -> list:
        """[[path, commit, sprint, where that sprint started]]. ValueError stops the run."""
        for wait in (0.2, 1, None):                 # a virus scanner can hold a new file for a moment
            try:
                with open(self._refused_file(), encoding="utf-8") as f:
                    return [[str(x) for x in (path, sha, task, start)] for path, sha, task, start in json.load(f)]
            except FileNotFoundError:
                return []
            except (OSError, TypeError) as e:
                if wait is None or isinstance(e, TypeError):
                    raise ValueError(f"the list of refused changes: {e}") from None
                time.sleep(wait)
        return []

    def _left_over(self, head: str, base: str, mine: set) -> tuple:
        """(the refused changes of earlier sprints that are still in `head`, as nobody has touched the
        file since, the files where this sprint took one back). A file this sprint changed is judged
        from before the refused change on."""
        ws, out, back = self._ws(), [], set()
        for row in self._refused():
            path, sha, _task, start = row
            upto = base if path in mine else head
            if not (sha == upto or ws.is_ancestor(sha, upto)) or ws.run(
                    "log", "--format=%H", "-n", "1", f"{sha}..{upto}", "--", f":(literal){path}").strip():
                continue
            if path in mine:
                now, was = Tree(ws, head), Tree(ws, start)
                st = "A" if path not in was.files else "D" if path not in now.files else "M"
                if now.text(path) == was.text(path) or not self._judges_changed([(st, path)], now, was)[0]:
                    back.add(path)
                    continue
            out.append(row)
        return out, back - {r[0] for r in out}

    def _refused_note(self, task_id: str, base: str, head: str, paths: list, kept: list) -> None:
        ws = self._ws()
        with _REFUSED_LOCK:
            was = self._refused()
            now = [r for r in was if r not in kept and not (
                r[2] == task_id and r[3] == base and r[0] in paths and ws.is_ancestor(r[1], head))]
            now = (now + [[p, head, task_id, base] for p in paths])[-200:]
            if now == was:
                return
            try:
                os.makedirs(os.path.dirname(self._refused_file()), exist_ok=True)
                tmp = self._refused_file() + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(now, f)
                try:
                    os.replace(tmp, self._refused_file())
                except PermissionError:
                    time.sleep(1)
                    os.replace(tmp, self._refused_file())
            except OSError as e:
                PL.LOG.warning("%s: a refused change could not be noted: %s", self.p.id, e)

    def _not_committed(self, revision: str) -> str:
        """Without a copy the checks run in the working folder: what lies there has to be the commit
        that was judged, as far as it decides what is installed and run."""
        ws = self._ws()
        if ws.head() != revision:
            return "the working folder is at another commit"
        tree = Tree(ws, revision)
        runs, _, lists = self._named([tree])
        sure = {J.plain(f) for f in PKG.setup_inputs(tree.read, self.cfg()["setup_command"], self.cfg()["setup_files"])}
        bad = [p for p in sorted({p.replace("\\", "/") for _, p in ws.status()}) if J.plain(p) in runs | lists | sure
               or J.is_one(p, [*self.cfg()["locked_files"], self._acceptance()]) or PKG.is_about(p)]
        return "changed and not committed in the working folder: " + ", ".join(bad[:NAMED_MAX]) if bad else ""

    def _refusal(self, spec: TaskSpec, phase: str, revision: str, base: str) -> tuple:
        """(what judges the sprint as rows, whether its commit may be installed and run)."""
        rows = self._judged(spec, revision, base)
        if phase != "verify":
            # a change that came with the closing commit; the rest was said before the review
            rows = [r for r in rows if r.required and r.result != PASS and r.check != "software.acceptance"]
        if not any(r.required and r.result != PASS for r in rows) and not self.cfg()["fresh_copy"]:
            try:
                why = self._not_committed(revision)
            except (G.GitError, ValueError, RecursionError) as e:
                why = f"the working folder could not be compared with the commit: {e}"
            if why:
                rows.append(VerificationResult("software.place", UNKNOWN, True, "", why[:600], revision, time.time()))
        bad = [r for r in rows if r.required and r.result != PASS]
        if bad:
            bad[0].detail += ". Because of this nothing was installed and no check was run"
        return rows, not bad

    def _diff_line(self, base: str, head: str, path: str, most: int = 700) -> str:
        """The changed lines of one file in one line (the review packet shows a row's last lines)."""
        try:
            text = self._ws().run("diff", "-U0", "--no-color", "--no-ext-diff", "--no-renames",
                                  f"{base}..{head}", "--", f":(literal){path}", check=False)
        except G.GitError:
            return ""
        rows = [x for x in text.splitlines() if x[:1] in "+-" and not x.startswith(("+++ ", "--- "))]
        line = " | ".join(" ".join(x.split()) for x in rows if x[1:].strip())
        return line[:most] + (" ... (the diff has the rest)" if len(line) > most else "")

    def _installs(self, names: list, c: dict, head: str, base: str, trees: tuple) -> list:
        """Every change to what gets installed, in words: lists, lock files, what they include, and
        packages that are in the repository themselves."""
        if not names:
            return []
        new_tree, old_tree = trees
        reads = {J.plain(f) for t in trees for f in PKG.setup_inputs(
            t.read, c["setup_command"], c["setup_files"])} | self._named(list(trees))[2]
        said = {"A": "added", "D": "removed"}
        rows, packed, folders = [], [], {}
        for st, p in names:
            if PKG.ARCHIVE.search(p):
                packed.append(f"{p} ({said.get(st, 'changed')}, a package in the repository)")
            elif re.search(r"(^|/)(node_modules|site-packages)/", p, re.I):
                top = re.match(r"(.*?(?:node_modules|site-packages)/(?:@[^/]+/)?[^/]+)", p, re.I).group(1)
                folders[top] = f"{top} (changed, an installed package in the repository)"
            elif J.plain(p) in reads or PKG.is_about(p):
                rows.append((st, p))
        out = []
        for i, (st, p) in enumerate(rows[:NAMED_MAX]):
            name = J.plain(p).rsplit("/", 1)[-1]
            new = "" if st == "D" or i >= 4 else PKG.lock_news(
                name, "" if st == "A" else old_tree.text(p), new_tree.text(p)) or self._diff_line(base, head, p, 400)
            out.append(f"{p} ({said.get(st, 'changed')})" + (f": {new}" if new else ""))
        if len(rows) > NAMED_MAX:
            out.append(f"and {len(rows) - NAMED_MAX} more such files")
        for more in (packed, list(folders.values())):
            out += more[:NAMED_MAX] + ([f"and {len(more) - NAMED_MAX} more of them"] if len(more) > NAMED_MAX else [])
        return out

    def _for_the_review(self, names: list, c: dict, head: str, base: str, allowed: list = (),
                        rest: list = (), trees: tuple = ()) -> list:
        """What no check can judge: judges the sprint was allowed to change, older tests that were
        changed, what gets installed, hooks. One line each, the packet shows eight."""
        def some(rows: list) -> str:
            return ", ".join(rows[:NAMED_MAX]) + (f" and {len(rows) - NAMED_MAX} more"
                                                  if len(rows) > NAMED_MAX else "")
        tests = [p for st, p in names if (st != "A" or p in rest) and re.search(r"(^|/)(tests?|specs?|__tests__)/|"
                                                                r"(^|/)test_[^/]*$|[._](test|spec)\.\w+$", p, re.I)]
        installs = self._installs(names, c, head, base, trees)
        entries = [p for _, p in names if p == (self.p.tasks.get("file") or "").replace("\\", "/")
                   and J.PLAN_KEY in self._diff_line(base, head, p, 100000)]
        works_on = [p for p in rest if p not in tests]
        hooks = [p for _, p in names if J.is_one(p, list(HOOK_FILES))]
        lines = []
        for st, p, what in list(allowed)[:2]:
            how = "; ".join(what) or self._diff_line(base, head, p) or {"D": "removed"}.get(st, "changed")
            lines.append(f"this sprint was allowed to change what its checks do, in {p}: {how}"[:1100])
        if len(allowed) > 2:
            lines.append(f"and in {some([p for _, p, _ in allowed[2:]])}")
        if installs:
            lines.append("what gets installed for the checks changed; look at each, a new package above all: "
                         + "; ".join(installs))
        lines += [t for t, rows in (
            (f"tests from before this sprint were changed or removed: {some(tests)}", tests),
            (f"files a check names and works on: {some(works_on)}", works_on),
            (f"{some(entries)}: this sprint changed what a sprint may change in its checks ({J.PLAN_KEY}); no "
             "session may do that", entries),
            (f"files that run on a commit or change how git writes files: {some(hooks)}", hooks)) if rows]
        return [VerificationResult("software.for_the_review", PASS, False, f"git {base[:12]}..{head[:12]}",
                                   "look at these yourself: " + "\n".join(lines), head, time.time())] \
            if lines else []

    def diff_priority(self, path: str, spec: TaskSpec) -> int:
        """Files that decide come first in the diff the review gets."""
        return 0 if J.is_one(path, self.cfg()["locked_files"]) else super().diff_priority(path, spec)

    # -- doctor ------------------------------------------------------------------------

    def doctor(self) -> list[tuple[str, str, str]]:
        c, out = self.cfg(), super().doctor()
        n = sum(1 for x in self.p.checks if x.required and x.phase == "verify")
        out.append((PASS if n else FAIL, "checks", f"{n} required" if n else "no required check is named"))
        out.append((PASS if c["fresh_copy"] else "WARN", "where they run",
                    "a copy of the commit" if c["fresh_copy"] else
                    "the working folder: ignored files there can change a result"))
        return out
