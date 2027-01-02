"""Small tasks cut from a game's own past, and how one is judged. The Luau half of
foundry_coordinator/fixed_tasks.py ([automation] fixed_tasks).

A task is one small step of a finished sprint that the fast tests (Lune) can decide: first "a commit
with the failing tests, then a commit that makes them pass", then small sprints as a whole. Everything
happens in small copies; the game's folder and its git are only read."""

from __future__ import annotations

import collections
import hashlib
import os
import re
import shutil
import stat
import subprocess
import sys
import time

from ... import procjob
from ... import session_grades as SG
from ... import work_cards as WC
from ...fixed_tasks import TASK
from . import broken_lines as RB

SOURCE = RB.SOURCES                              # src/**.lua(u)
TESTS = re.compile(r"^tests/lune/")
SPEC = re.compile(r"^tests/lune/specs/(?:.*/)?([^/]+?)(?:\.spec)?\.luau?$")
RUNNER = "tests/lune/run.luau"
# what a copy never holds: the plans, notes, evidence and logs of the game, and the agents' own files
NOT_IN_COPY = re.compile(r"^(?:docs?|\.plan|\.git|\.github|\.kilo|\.opencode|\.claude|plans?|evidence|tmp|logs?)(?:/|$)|"
                         r"(?:^|/)(?:[^/]+\.(?:md|log)|kilo\.jsonc?|opencode\.jsonc?)$", re.I)
FILES_MOST, LINES = 5, (5, 200)                  # of code, in the solution
SPECS_MOST, DECIDE_MOST, KEEP_MOST = 6, 20, 300
EACH = 2                                         # tasks from one sprint
COMMITS = 12000                                  # of the main branch, newest first
RUN_S = 300                                      # one run of the task's own tests
SPAN = 80                                        # commits between a small sprint's first and its last


class Bad(RuntimeError):
    """This step is no task, or the copy cannot be used: the words say why."""


class Unended(Bad):
    """The tests did not end or did not run at all: the step, or a busy computer."""


def _key(sprint: str, start: str, solution: str) -> str:
    return hashlib.sha256(f"{sprint}:{start}:{solution}".encode()).hexdigest()[:12]


def _unlock(func, path, _exc) -> None:
    """git's own files are read-only on Windows."""
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except OSError:
        pass


def remove(path: str) -> bool:
    """The folder is gone (a program that ends may hold a file a moment longer)."""
    for n in range(4):
        if not os.path.lexists(path):
            return True
        if n:
            time.sleep(0.5 * n)
        shutil.rmtree(path, **{"onexc" if sys.version_info >= (3, 12) else "onerror": _unlock})
    return not os.path.lexists(path)


def results(text: str) -> tuple:
    """(names that passed, the failing lines, whether the run came to its end)."""
    good, bad, whole = [], [], False
    for line in (text or "").splitlines():
        line = line.rstrip()
        if line.startswith("PASS: "):
            good.append(re.sub(r" \(cached\)$", "", line[6:]))
        elif line.startswith("FAIL: "):
            bad.append(line[6:])
        elif re.match(r"LUNE \d+/\d+ (?:PASS|FAIL)", line):
            whole = True
    # a name that also failed once did not pass
    lost = {g for g in good for b in bad if b == g or b.startswith(g + " \u2014 ")}
    return frozenset(good) - lost, bad, whole


class Game:
    """One project's side of it. Every method but `command` may run in a thread."""

    def __init__(self, adapter):
        self.a = adapter
        self.ws = adapter.p.workspace
        self.git = SG.Git(self.ws, timeout=300)

    # -- the test program --------------------------------------------------------------------

    def lune(self) -> list:
        """The test program, as the start of a command."""
        x = self.a.cfg.get("lune") or shutil.which("lune")
        if not x:
            raise Bad("lune is not on PATH")
        return [x]

    def version(self) -> str:
        """Which test program proves the tasks; another one proves them again."""
        v = self.a._lune_version(self.lune()[0])
        if not v:
            raise Bad("lune does not say its version")
        return v

    def command(self, specs: list) -> str:
        """The one command a session may run."""
        return f"{self.a.cfg.get('lune') or 'lune'} run {RUNNER} -- {' '.join(specs)}"

    def rule(self) -> str:
        """The same as a permission pattern."""
        return f"{self.a.cfg.get('lune') or 'lune'} run {RUNNER}*"

    def run(self, at: str, specs: list) -> tuple:
        # the code under test was written by a model that nobody watches: it is handed no key
        env = {k: v for k, v in os.environ.items() if not re.search(r"KEY|TOKEN|PASSWORD|SECRET", k, re.I)}
        for name, v in (("LUNE_CACHE_DIR", ""), ("LUNE_WORKERS", "2"), ("LUNE_FULL", "1"), ("LUNE_LOG", "")):
            for k in self.a._env_names(name):
                env.pop(k, None)
                if v:
                    env[k] = v
        try:
            r = procjob.run([*self.lune(), "run", RUNNER, "--", *specs], cwd=at, env=env, capture_output=True,
                            text=True, encoding="utf-8", errors="replace", timeout=RUN_S)
        except subprocess.TimeoutExpired:
            return frozenset(), [f"the tests did not end within {RUN_S} seconds"], False
        return results(r.stdout)

    # -- cutting -----------------------------------------------------------------------------

    def candidates(self, done: dict, skip) -> list:
        """[{key, sprint, kind, start, solution, title, src, tests, lines}] of these finished sprints
        ({sprint: when it finished}): "tests first" steps before whole sprints, the newest first."""
        skip = set(skip)
        rows = []                                # newest first
        text = self.git("log", "-n", str(COMMITS), "--no-merges", "--topo-order", "--no-renames", "--name-only",
                        "--format=%x1e%H%x1f%P%x1f%s%x1f", "HEAD", "--")
        for rec in text.split("\x1e")[1:]:
            p = rec.split("\x1f")
            if len(p) != 4:
                continue
            who = next((n for n, _ in reversed(SG.names(p[2], done)) if n in done), "")
            rows.append({"sha": p[0], "parent": p[1], "subject": p[2], "sprint": who,
                         "files": [SG.unquote(f) for f in p[3].split("\n") if f]})
        by = {r["sha"]: r for r in rows}
        steps, whole = [], []
        mine: dict = collections.defaultdict(list)
        for r in rows:
            if r["sprint"]:
                mine[r["sprint"]].append(r)
        for r in rows:
            a = by.get(r["parent"])
            if not r["sprint"] or a is None or a["sprint"] != r["sprint"]:
                continue
            if any(SPEC.match(f) for f in a["files"]) and not any(f.startswith("src/") for f in a["files"]) \
                    and any(SOURCE.match(f) for f in r["files"]):
                steps.append((r["sprint"], "step", a["sha"], r["sha"], r["subject"]))
        for sprint, rs in mine.items():
            if rs[-1]["parent"] and any(SPEC.match(f) for r in rs for f in r["files"]):
                whole.append((sprint, "sprint", rs[-1]["parent"], rs[0]["sha"], ""))
        order = lambda x: -done[x[0]]                                  # noqa: E731
        out = []
        for sprint, kind, start, solution, subject in [*sorted(steps, key=order), *sorted(whole, key=order)]:
            k = _key(sprint, start, solution)
            if k not in skip:
                out.append({"key": k, "sprint": sprint, "kind": kind, "start": start, "solution": solution,
                            "subject": subject})
        return out

    def _whole_alone(self, x: dict) -> None:
        """A whole sprint is a task only when nobody else's work lies between its commits."""
        got = self.git("log", "-n", str(SPAN + 1), "--no-merges", "--name-only", "--format=%x1e%s%x1f",
                       f"{x['start']}..{x['solution']}", "--").split("\x1e")[1:]
        if len(got) > SPAN:
            raise Bad("too many commits lie between its first and its last")
        for rec in got:
            subject, _, files = rec.partition("\x1f")
            if x["sprint"] not in [n for n, _ in SG.names(subject, [x["sprint"]])] and \
                    any(f.startswith(("src/", "tests/")) for f in files.split("\n")):
                raise Bad("another sprint's work lies between its commits")

    def describe(self, x: dict) -> dict:
        """The step with its files and its words; raises Bad when it is none of the right size."""
        if x["kind"] == "sprint":
            self._whole_alone(x)
        span = (x["start"], x["solution"])
        said = self.git("diff", "--no-renames", "--name-status", "-z", *span, "--").split("\0")
        files = dict(zip(said[1::2], said[0::2]))
        code = sorted(f for f in files if f.startswith("src/"))
        if not code or len(code) > FILES_MOST or not all(SOURCE.match(f) for f in code):
            raise Bad(f"it changes {len(code)} files of code")
        n = sum(int(a) + int(b) for a, b in re.findall(
            r"^(\d+)\t(\d+)\t", self.git("diff", "--no-renames", "--numstat", *span, "--", *code), re.M))
        if not LINES[0] <= n <= LINES[1]:
            raise Bad(f"it changes {n} lines of code")
        tests = sorted(f for f in files if TESTS.match(f))
        first = [f for f in self.git("show", "--format=", "--name-only", "--no-renames", x["start"], "--").split("\n")
                 if TESTS.match(f)] if x["kind"] == "step" else []
        gone = {f for f in files if files[f].startswith("D")}
        specs = sorted({SPEC.match(f)[1] for f in {*tests, *first} - gone if SPEC.match(f)})
        if not specs or len(specs) > SPECS_MOST:
            raise Bad(f"it changes {len(specs)} files of tests")
        # the sprint's own words, from its plan as it was before the step
        sprint = x["sprint"]
        plan = WC.plan_at(self.git, x["start"], sprint)
        if not plan and x["kind"] == "sprint":   # written with its first commit
            own = self.git("rev-list", "--reverse", "--no-merges", f"{x['start']}..{x['solution']}").split()
            plan = WC.plan_at(self.git, own[0], sprint) if own else ""
        subject = next((s for n, s in reversed(SG.names(x["subject"], [sprint])) if n == sprint), x["subject"])
        title = re.sub(rf"^{re.escape(sprint)}\s*:?\s*", "", subject) or WC.title_of(plan, sprint)
        return {**x, "src": code, "tests": tests, "specs": specs, "lines": n, "title": title[:200],
                "goal": WC.goal_of(plan, sprint), "plan_files": WC.plan_files(plan)[:200],
                "at": float(self.git("show", "-s", "--format=%ct", x["start"]).strip() or 0)}

    # -- the copies --------------------------------------------------------------------------

    def _blob(self, rev: str, path: str):
        """The file as it is at `rev`, None when it is not there."""
        r = procjob.run(["git", "-C", self.ws, "cat-file", "blob", f"{rev}:{path}"], capture_output=True, timeout=120,
                        env=SG.git_env(None, GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0"))
        return r.stdout if r.returncode == 0 else None

    @staticmethod
    def _put(at: str, path: str, data) -> None:
        full = os.path.join(at, *path.split("/"))
        if data is None:
            if os.path.exists(full):
                os.remove(full)
            return
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as f:
            f.write(data)

    def base(self, x: dict, at: str) -> None:
        """The start of a task, with its tests: what the test program reads, and no document."""
        remove(at)
        RB.copy_inputs(self.ws, x["start"], at, lambda p: not NOT_IN_COPY.search(p))
        for top, dirs, files in os.walk(at):
            if os.path.relpath(top, at).split(os.sep)[0] in ("Packages", "ServerPackages", "DevPackages"):
                dirs[:] = []
                continue
            for d in list(dirs):
                if NOT_IN_COPY.search(d) and not os.path.islink(os.path.join(top, d)):
                    shutil.rmtree(os.path.join(top, d), ignore_errors=True)
                    dirs.remove(d)
            for f in files:
                if NOT_IN_COPY.search(f):
                    os.remove(os.path.join(top, f))
        for p in x["tests"]:
            self._put(at, p, self._blob(x["solution"], p))

    def copy(self, x: dict, at: str, extra: dict) -> None:
        """The folder a session works in: the start as the one commit of a git of its own, which has the mark.
        `extra`: {file name: text}, the coding server's own settings."""
        self.base(x, at)
        for name, text in extra.items():
            self._put(at, name, text.encode("utf-8"))
        env = SG.git_env(None, GIT_TERMINAL_PROMPT="0", GIT_AUTHOR_DATE="2000-01-01T00:00:00Z",
                         GIT_COMMITTER_DATE="2000-01-01T00:00:00Z")
        for args in (["init", "-q"], ["add", "-A", "-f"], ["commit", "-q", "--no-verify", "-m", f"{TASK}{x['key']}: start"]):
            r = procjob.run(["git", "-c", "core.autocrlf=false", "-c", "core.safecrlf=false", "-c", "core.hooksPath=",
                             "-c", "commit.gpgsign=false", "-c", "user.name=game", "-c", "user.email=game@example.com",
                             "-c", "gc.auto=0", "-C", at, *args], capture_output=True, text=True, encoding="utf-8",
                            errors="replace", timeout=300, env=env)
            if r.returncode:
                raise Bad(f"git {args[0]} failed in the copy")

    def prove(self, x: dict, at: str) -> dict:
        """{decide, keep}: the tests that fail at the start and pass with the real code, and those that
        pass both times. Each run is made twice and must say the same."""
        try:
            self.base(x, at)
            before = [self.run(at, x["specs"]) for _ in range(EACH)]
            for p in x["src"]:
                self._put(at, p, self._blob(x["solution"], p))
            after = [self.run(at, x["specs"]) for _ in range(EACH)]
        finally:
            remove(at)
        if not all(r[2] for r in before + after):
            raise Unended("the tests did not come to their end in the copy")
        if before[0][0] != before[1][0] or after[0][0] != after[1][0]:
            raise Bad("the same tests said two things about the same code")
        decide, keep = sorted(after[0][0] - before[0][0]), sorted(after[0][0] & before[0][0])
        if not decide:
            raise Bad("no test fails at the start and passes with the real code")
        if len(decide) > DECIDE_MOST or len(keep) > KEEP_MOST:
            raise Bad(f"{len(decide)} tests would decide")
        return {"decide": decide, "keep": keep}

    def judge(self, x: dict, work: str, at: str) -> dict:
        """{solved, failing: [line]}: the session's files under src, in a fresh copy with our tests."""
        try:
            self.base(x, at)
            remove(os.path.join(at, "src"))
            shutil.copytree(os.path.join(work, "src"), os.path.join(at, "src"), symlinks=True)
            good, bad, whole = self.run(at, x["specs"])
        except OSError as e:
            return {"solved": False, "failing": [f"src cannot be read: {type(e).__name__}"]}
        finally:
            remove(at)
        want = {*x["decide"], *x["keep"]}
        missing = sorted(want - good)
        lines = [b for b in bad if any(b == m or b.startswith(m + " \u2014 ") for m in missing) or ":: <" in b or not whole]
        told = [m for m in missing if not any(b.startswith(m) for b in lines)]
        return {"solved": whole and not missing, "failing": [*lines[:12], *(f"{m} did not pass" for m in told[:12])]}

    def own_checks(self, work: str) -> tuple:
        """({path: hash} of the specs a session added to its folder, whether it has changed code too)."""
        own, code = {}, False
        for p, _ in self.changed(work):
            full = os.path.join(work, *p.split("/"))
            if SPEC.match(p) and os.path.isfile(full) and not self._at_start(work, p):
                own[p] = self._hash(full)
            code = code or p.startswith("src/")
        return dict(sorted(own.items())[:SPECS_MOST]), code

    @staticmethod
    def _at_start(work: str, path: str) -> bool:
        r = procjob.run(["git", "-C", work, "ls-files", "--", path], capture_output=True, text=True,
                        encoding="utf-8", errors="replace", timeout=60, env=SG.git_env(None, GIT_OPTIONAL_LOCKS="0"))
        return r.returncode != 0 or bool(r.stdout.strip())

    @staticmethod
    def _hash(full: str) -> str:
        with open(full, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()

    def own_failing(self, work: str, own: dict) -> list:
        """What is wrong with the session's own checks now ([] = they stand as recorded and pass)."""
        out = []
        for p, sha in own.items():
            full = os.path.join(work, *p.split("/"))
            if not os.path.isfile(full) or self._hash(full) != sha:
                out.append(f"{p}: your own check was changed after it was recorded; put it back as it was")
        if out:
            return out
        names = [SPEC.match(p).group(1) for p in own]
        good, bad, whole = self.run(work, names)
        mine = [b for b in bad if b.split(" :: ")[0] in names] or ([] if whole else bad[:3])
        quiet = [n for n in names if not any(g.startswith(n + " :: ") for g in good) and not any(
            b.startswith(n + " :: ") for b in bad)]
        return [*mine[:12], *(f"{n}: your own check printed no result" for n in quiet)]

    def changed(self, work: str) -> list:
        """[(path, what the session added to it, None for a new file too large to read)] of its folder, its
        tests included."""
        env = SG.git_env(None, GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")

        def git(*args) -> str:
            r = procjob.run(["git", "-c", "core.quotePath=false", "-c", "core.hooksPath=", "-C", work, *args],
                            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, env=env)
            if r.returncode:
                raise Bad("its folder cannot be read any more")
            return r.stdout
        start = git("rev-list", "--max-parents=0", "HEAD").split()[-1]
        out: dict = {}
        at = ""
        for line in git("diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--no-color", "-U0", start, "--").split("\n"):
            if line.startswith("+++ "):
                at = line[6:] if line.startswith("+++ b/") else ""
            elif line.startswith("+") and at:
                out[at] = out.get(at, "") + line[1:] + "\n"
        for p in git("ls-files", "-o", "-z", "--", ".").split("\0"):
            full = os.path.join(work, *p.split("/"))
            # (only what the coding server writes itself is passed over)
            if p and not p.startswith((".kilo/", ".opencode/")) and os.path.isfile(full):
                if os.path.getsize(full) >= 1_000_000:
                    out[p] = None
                    continue
                with open(full, encoding="utf-8", errors="replace") as f:
                    out[p] = f.read()
        return sorted(out.items())


__all__ = ["Bad", "Game", "remove", "results"]
