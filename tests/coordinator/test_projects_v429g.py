"""Projects that are not games, the coordinator's side (v0.181.432): the adapter that runs a
project's own checks where a session cannot change them. Every repository here is a throwaway one,
and nothing is downloaded."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import types

import pytest

from foundry_automation import project_kind as PK
from foundry_coordinator import cli, procjob
from foundry_coordinator import states as S
from foundry_coordinator.adapters import git as G
from foundry_coordinator.adapters import build_project, load_adapter
from foundry_coordinator.adapters.project import AdapterError, GenericAdapter
from foundry_coordinator.profile import ProfileError, load
from foundry_coordinator.projects.software import place as PL
from foundry_coordinator.projects.software import judges as J
from foundry_coordinator.projects.software import packages as PKG
from foundry_coordinator.projects.software.adapter import SoftwareAdapter
from foundry_coordinator.projects.software.judges import is_one
from tests.coordinator.helpers import (coordinator, git, make_repo, run_until, write_ok,
                                       write_profile)
from tests.stand_in import stand_in

TASKS = [{"id": "S-1", "title": "first", "spec": "do it", "scope": ["src/a.txt", "docs/S-1.md"]},
         {"id": "S-2", "title": "second", "spec": "do it", "scope": ["src/b.txt", "tests/conftest.py"],
          "changes_checks": ["tests/conftest.py"]}]
FILES = {"src/a.txt": "0", "tests/test_old.py": "x = 1\n", "tests/conftest.py": "# ours\n",
         "pytest.ini": "[pytest]\n", "tests/acceptance/S-1/test_a.py": "# the owner's\n",
         "req.txt": "one\n"}
# the project's own check: prints what it can see and where it is
LOOK = ("import json, os, sys\n"
        "print('ENV ' + json.dumps(dict(os.environ)))\n"
        "print('CWD ' + os.getcwd())\n"
        "print('FILES ' + json.dumps(sorted(os.path.relpath(os.path.join(d, n)).replace(os.sep, '/')"
        " for d, _, ns in os.walk('.') for n in ns)))\n"
        "print('EXE ' + sys.executable)\n")


def toml(v) -> str:
    return json.dumps(v)


@pytest.fixture()
def make(tmp_path, monkeypatch):
    monkeypatch.setattr(G, "HOOKS_OFF", {})

    def build(software=None, checks=None, files=None, tasks=TASKS, pid="tool", **profile):
        root, _ = make_repo(tmp_path, pid, tasks, {**FILES, "look.py": LOOK, **(files or {})})
        sw = {"kind": "blank", **(software or {})}
        rows = checks if checks is not None else [{"name": "look", "command": ["{python}", "look.py"]}]
        text = "".join("[[verify.checks]]\n" + "".join(f"{k} = {toml(v)}\n" for k, v in r.items())
                       for r in rows)
        text += f'[adapter]\nmodule = "{PK.ADAPTER}"\n[software]\n' + "".join(
            f"{k} = {toml(v)}\n" for k, v in sw.items())
        path = write_profile(tmp_path, pid, root, checks=text, publish="none", **profile)
        path.write_text(path.read_text().replace('"docs", "art"', '"docs", "tests", "package.json"'))
        prof = load(str(path))
        return types.SimpleNamespace(root=root, path=path, prof=prof, state=str(tmp_path / "state"),
                                     ad=load_adapter(prof, str(tmp_path / "state")))
    return build


def commit(root, files: dict, msg="S-1: work") -> str:
    for rel, text in files.items():
        p = root / rel
        if text is None:
            p.unlink()
            continue
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", msg)
    return git(root, "rev-parse", "HEAD")


def run(e, base="", head="", task="S-1", phase="verify") -> dict:
    head = head or git(e.root, "rev-parse", "HEAD")
    rows = e.ad.verify(e.ad.describe(task), phase, head, base or head)
    return {r.check: r for r in rows}


def said(row, what: str):
    with open(row.evidence, encoding="utf-8") as f:
        line = next(x for x in f.read().splitlines() if x.startswith(what + " "))
    return line[len(what) + 1:]


# ------------------------------------------------------------------ what a check sees, and where

def test_a_check_sees_no_key_and_no_variable_of_foundry(make, monkeypatch):
    for k in ("FOUNDRY_COORDINATOR_KEY", "FOUNDRY_ROUTER_URL", "KILO_SERVER_PASSWORD", "MY_API_KEY",
              "SOME_TOKEN", "PRIVATE_THING", "JAVA_HOME", "PYTHONPATH"):
        monkeypatch.setenv(k, "x1")
    e = make({"check_env": ["JAVA_HOME"]})
    row = run(e)["look"]
    assert row.result == "PASS", row.detail
    env = json.loads(said(row, "ENV"))
    assert env["JAVA_HOME"] == "x1"
    assert [k for k, v in env.items() if v == "x1"] == ["JAVA_HOME"]
    assert not [k for k in env if k.upper().startswith(("FOUNDRY", "KILO", "OPENCODE"))]
    home = env["USERPROFILE"] if os.name == "nt" else env["HOME"]
    assert home.startswith(e.state) and env["TMP"].startswith(e.state)


def test_the_checks_run_on_exactly_the_commit(make):
    e = make(files={".gitignore": "ignored.py\n"})
    (e.root / "ignored.py").write_text("x")                 # git does not show this one
    (e.root / "left.txt").write_text("x")
    (e.root / "src" / "a.txt").write_text("changed, not committed")
    row = run(e)["look"]
    files = json.loads(said(row, "FILES"))
    assert set(files) == set(git(e.root, "ls-files").splitlines())
    cwd = said(row, "CWD")
    assert os.path.realpath(e.state) in os.path.realpath(cwd) and not os.path.exists(cwd)
    assert os.listdir(os.path.join(e.state, PL.COPIES)) == []       # nothing is left behind
    assert git(e.root, "status", "--porcelain")                     # the working folder is untouched

    e.prof.raw["software"]["fresh_copy"] = False                    # a deploy changes it in place
    row = run(e)["look"]
    assert os.path.samefile(said(row, "CWD"), e.root) and "ignored.py" in json.loads(said(row, "FILES"))


def test_the_copy_holds_the_committed_bytes(make, tmp_path):
    e = make(files={".gitattributes": "*.txt text eol=crlf\n*.dat filter=evil\n"})
    git(e.root, "config", "filter.evil.smudge", "false")
    (e.root / "src" / "b.dat").write_bytes(b"\x00\r\n\xff")
    sha = commit(e.root, {"src/late.txt": "late\n"})
    dest = str(tmp_path / "copy")
    assert PL.copy_commit(str(e.root), sha, dest) == len(git(e.root, "ls-files").splitlines())
    with open(os.path.join(dest, "src", "b.dat"), "rb") as f:
        assert f.read() == b"\x00\r\n\xff"
    with open(os.path.join(dest, "src", "late.txt"), "rb") as f:
        assert f.read() == b"late\n"
    with pytest.raises(PL.PlaceError):
        PL.copy_commit(str(e.root), "0" * 40, str(tmp_path / "none"))
    assert [PL._bad_name(x) for x in ("a/b", "../x", "/x", "a/.git/hooks/x", "a//b")] == \
        [False, True, True, True, True]


# ------------------------------------------------------------------ the verdict

def test_verdicts(make):
    e = make(checks=[
        {"name": "ok", "command": ["{python}", "-c", "print('3 passed')"], "pass_regex": "^3 passed"},
        {"name": "bad", "command": ["{python}", "-c", "import sys; print('no'); sys.exit(3)"]},
        {"name": "words", "command": ["{python}", "-c", "print('odd')"], "pass_regex": "^even$"},
        {"name": "gone", "command": ["no-such-program-here"]},
        {"name": "late", "command": ["{python}", "-c", "import time; print('so far', flush=True); time.sleep(60)"],
         "timeout_seconds": 2},
        {"name": "left", "command": ["{python}", "-c", "open('out.xml', 'w').close()"], "evidence": "out.xml"},
        {"name": "task", "command": ["{python}", "-c", "import sys; print(sys.argv[1:])", "{task}", "{sha}"]},
        {"name": "end", "phase": "closeout", "command": ["{python}", "-c", "print('closed')"]}])
    t0 = time.time()
    got = run(e)
    assert time.time() - t0 < 50
    assert {k: r.result for k, r in got.items() if not k.startswith("software.")} == {
        "ok": "PASS", "bad": "FAIL", "words": "FAIL", "gone": "UNKNOWN", "late": "UNKNOWN",
        "left": "PASS", "task": "PASS"}
    assert "exit code 3" in got["bad"].detail and "timed out after 2s" in got["late"].detail
    assert "so far" in got["late"].detail and "'S-1'" in got["task"].detail
    assert {k: r.result for k, r in run(e, phase="closeout").items()} == {"end": "PASS"}
    # the same command on a game's project gives the same verdict
    plain = GenericAdapter(e.prof, e.state).verify(e.ad.describe("S-1"), "closeout", got["ok"].revision, "")
    assert [(r.check, r.result) for r in plain] == [("end", "PASS")]


def test_a_check_finds_a_script_of_the_project_and_never_one_beside_the_coordinator(make, tmp_path, monkeypatch):
    there = tmp_path / "coordinator"
    (there / "scripts").mkdir(parents=True)
    win = os.name == "nt"
    name = "check.cmd" if win else "check.sh"
    text = "@echo {0}\n" if win else "#!/bin/sh\necho {0}\n"
    for p in (there / name, there / "scripts" / name):
        stand_in(p, text.format("WRONG"))
    monkeypatch.chdir(there)
    e = make(files={f"scripts/{name}": text.format("RIGHT")},
             checks=[{"name": "a", "command": [f"scripts/{name}"]}, {"name": "b", "command": [f"./scripts/{name}"]},
                     {"name": "c", "command": [name]}, {"name": "d", "command": [f"scripts/no-{name}"]}])
    if not win:
        git(e.root, "update-index", "--chmod=+x", f"scripts/{name}")
        git(e.root, "commit", "-q", "-m", "x")
    got = run(e)
    assert [got[k].result for k in "abcd"] == ["PASS", "PASS", "UNKNOWN", "UNKNOWN"], got
    assert "RIGHT" in got["a"].detail and "RIGHT" in got["b"].detail


def test_no_required_check_is_never_a_pass(make):
    e = make()
    e.prof.checks[0].required = False                              # a deploy while the sprint runs
    got = run(e)
    assert got["look"].result == "PASS"
    assert got["software.checks"].required and got["software.checks"].result == "UNKNOWN"
    e.prof.checks.clear()
    assert run(e)["software.checks"].result == "UNKNOWN"


def test_a_git_command_in_the_copy_finds_no_repository(make, tmp_path):
    e = make(checks=[{"name": "g", "command": ["git", "rev-parse", "--show-toplevel"]}])
    git(tmp_path, "init", "-q")                                    # above the state folder
    assert run(e)["g"].result == "FAIL"


@pytest.mark.skipif(os.name == "nt", reason="folders have no write right there, and links need one")
def test_a_read_only_folder_is_deleted_and_no_link_is_followed(tmp_path):
    outside = tmp_path / "mine.txt"
    outside.write_text("x")
    outside.chmod(0o400)
    d = tmp_path / "copy" / "go" / "mod"
    d.mkdir(parents=True)
    (d / "f").write_text("x")
    (d / "l").symlink_to(outside)
    d.chmod(0o500)
    d.parent.chmod(0o500)
    assert PL.remove(str(tmp_path / "copy")) and not (tmp_path / "copy").exists()
    assert outside.read_text() == "x" and outside.stat().st_mode & 0o777 == 0o400


def test_a_copy_that_stays_is_said(make, monkeypatch, tmp_path):
    lines = []
    monkeypatch.setattr(PL.LOG, "warning", lambda text, *a: lines.append(text % a))
    monkeypatch.setattr(PL.time, "sleep", lambda _s: None)
    monkeypatch.setattr(PL.shutil, "rmtree", lambda *a, **k: None)
    with PL.Place(str(tmp_path / "s"), ".", "x", fresh=False) as pl:
        pass
    assert len(lines) == 1 and pl.root in lines[0]


@pytest.mark.skipif(os.name == "nt", reason="links are plain files there")
def test_a_link_through_a_link_does_not_lead_out(make, tmp_path):
    e = make(files={"sub/x": "1", "ok/y": "1"})
    (e.root / "sub" / "l").symlink_to("..")
    (e.root / "fine").symlink_to("ok/y")
    good = commit(e.root, {})
    PL.copy_commit(str(e.root), good, str(tmp_path / "c1"))
    assert (tmp_path / "c1" / "fine").read_text() == "1"
    (e.root / "e").symlink_to("sub/l/../x")
    with pytest.raises(PL.PlaceError, match="leads out"):
        PL.copy_commit(str(e.root), commit(e.root, {}), str(tmp_path / "c2"))


def test_a_long_output_is_cut_and_never_hides_a_failure(make):
    big = "print('FAIL here' if {n} else '', flush=True); [print('x' * 999) for _ in range(300)]; print('3 passed')"
    e = make({"output_max_kb": 16}, checks=[
        {"name": "long", "command": ["{python}", "-c", big.replace("{n}", "0")], "pass_regex": "^3 passed"},
        {"name": "hides", "command": ["{python}", "-c", big.replace("{n}", "0")], "fail_regex": "^FAIL"}])
    got = run(e)
    assert got["long"].result == "PASS" and os.path.getsize(got["long"].evidence) < 40000
    with open(got["long"].evidence, encoding="utf-8") as f:
        assert "bytes of output left out" in f.read()
    assert got["hides"].result == "FAIL" and "could not be searched" in got["hides"].detail


@pytest.mark.parametrize("ends", ["by itself", "by the time limit"])
def test_everything_a_check_started_ends_with_it(tmp_path, ends):
    beat = tmp_path / "beat"
    child = f"import time\nwhile True:\n    open({str(beat)!r}, 'a').write('x'); time.sleep(0.05)\n"
    (tmp_path / "child.py").write_text(child)
    wait = "" if ends == "by itself" else "; time.sleep(60)"
    parent = ("import os, subprocess, sys, time; "
              "subprocess.Popen([sys.executable, 'child.py'], **({} if os.name == 'nt' else "
              "{'start_new_session': True})); time.sleep(1.5)" + wait)
    args = dict(cwd=str(tmp_path), env=PL.seen_env(str(tmp_path), str(tmp_path)), timeout=4, keep_bytes=1000)
    if wait:
        with pytest.raises(subprocess.TimeoutExpired):
            procjob.run_bounded([sys.executable, "-c", parent], **args)
    else:
        assert procjob.run_bounded([sys.executable, "-c", parent], **args)[0] == 0
    time.sleep(0.5)
    size = beat.stat().st_size
    assert size
    time.sleep(0.5)
    assert beat.stat().st_size == size


# ------------------------------------------------------------------ what judges the sprint

def test_a_sprint_cannot_change_what_judges_it(make):
    e = make()
    base = git(e.root, "rev-parse", "HEAD")
    lock = "software.locked_files"
    ok = commit(e.root, {"src/a.txt": "1", "tests/test_new.py": "", "tests/acceptance/S-1/test_b.py": ""})
    assert run(e, base)[lock].result == "PASS"
    for files in ({"pytest.ini": "[pytest]\naddopts = --co\n"}, {"src/conftest.py": "import os\n"},
                  {"src/Conftest.py": "import os\n"}, {"tests/conftest.py": None}, {"tox.ini": ""},
                  {"tests/acceptance/S-1/test_a.py": "# easier\n"},
                  {"tests/acceptance/S-1/test_a.py": None}):
        commit(e.root, files)
        row = run(e, base)[lock]
        assert row.result == "FAIL" and row.required and next(iter(files)) in row.detail, files
        git(e.root, "reset", "-q", "--hard", ok)
    # a file the sprint's entry named under changes_checks when it started is its work ...
    commit(e.root, {"tests/conftest.py": "# agreed\n"}, "S-2: work")
    assert run(e, base, task="S-2")[lock].result == "PASS"
    assert run(e, base, task="S-1")[lock].result == "FAIL"
    git(e.root, "reset", "-q", "--hard", ok)
    # ... and one it added to its list itself is not
    wider = [{**TASKS[0], "scope": ["src/a.txt", "pytest.ini"], "changes_checks": ["pytest.ini"]}, TASKS[1]]
    commit(e.root, {"tasks.json": json.dumps(wider, indent=1), "pytest.ini": "[pytest]\n# x\n"})
    assert run(e, base)[lock].result == "FAIL"


def test_acceptance_tests_are_asked_for_as_the_owner_set_it(make):
    e = make(files={"tests/acceptance/S-1/test_a.py": "", "tests/acceptance/README.md": ""})
    name = "software.acceptance"
    assert run(e)[name].result == "PASS"
    row = run(e, task="S-2")[name]
    assert (row.result, row.required) == ("FAIL", False) and "reported only" in row.detail
    e.prof.raw["software"]["acceptance"] = "require"
    assert run(e, task="S-2")[name].required
    e.prof.raw["software"]["acceptance"] = "off"
    assert name not in run(e, task="S-2")


def test_the_review_is_told_what_no_check_can_judge(make):
    e = make({"setup_files": ["req.txt"]})
    base = git(e.root, "rev-parse", "HEAD")
    assert "software.for_the_review" not in run(e, base)
    commit(e.root, {"tests/test_old.py": None, "req.txt": "two\n", ".pre-commit-config.yaml": "x"})
    row = run(e, base)["software.for_the_review"]
    assert not row.required and all(x in row.detail for x in (
        "tests/test_old.py", "req.txt", ".pre-commit-config.yaml"))


def test_a_name_that_windows_reads_as_another_is_that_file(make):
    e = make()
    base = git(e.root, "rev-parse", "HEAD")
    blob = git(e.root, "rev-parse", "HEAD:tests/conftest.py")
    for name in ("src/conftest.py.", "src/pytest.ini "):
        git(e.root, "-c", "core.protectNTFS=false", "update-index", "--add", "--cacheinfo", f"100644,{blob},{name}")
        git(e.root, "-c", "core.protectNTFS=false", "commit", "-q", "-m", "S-1: work")
        got = {r.check: r.result for r in e.ad.verify(e.ad.describe("S-1"), "verify",
                                                      git(e.root, "rev-parse", "HEAD"), base)}
        assert got["software.locked_files"] == "FAIL" and "look" not in got, name
        git(e.root, "-c", "core.protectNTFS=false", "reset", "-q", "--hard", base)
    if os.name == "nt":                                           # no judge, and still not written
        git(e.root, "-c", "core.protectNTFS=false", "update-index", "--add", "--cacheinfo", f"100644,{blob},src/x.py.")
        git(e.root, "-c", "core.protectNTFS=false", "commit", "-q", "-m", "S-1: work")
        got = {r.check: r.result for r in e.ad.verify(e.ad.describe("S-1"), "verify",
                                                      git(e.root, "rev-parse", "HEAD"), base)}
        assert got["software.place"] == "UNKNOWN" and "look" not in got
    for name in ("a/x.py.", "a./x", "x ", "nul", "a/COM1.txt", "CONFTE~1.PY", "a:b", "a\\b"):
        assert PL._bad_name(name, windows=True), name
    for name in ("a/x.py", ".gitignore", "console.py", "a~b.txt", "nullable.c"):
        assert not PL._bad_name(name, windows=True), name


def package(**kw) -> str:
    return json.dumps({"name": "x", "version": "1", "scripts": {"test": "jest", "build": "node src/b.js"},
                       "dependencies": {"left": "^1.0.0"}, **kw}, indent=1)


def js(make, **task):
    """A project whose check is `npm test`, as in the docs. npm itself is not started here."""
    tasks = [{"id": "S-1", "title": "t", "spec": "x", "scope": ["src/a.txt", "package.json"], **task}]
    return make(files={"package.json": package(scripts={"test": "node tools/run.js", "build": "node src/b.js"}),
                       "tools/run.js": "1", "src/b.js": "1", "src/a.txt": "0"},
                checks=[{"name": "test", "command": ["npm", "test"]}], tasks=tasks)


def judged(e, base) -> dict:
    head = git(e.root, "rev-parse", "HEAD")
    return {r.check: r for r in e.ad._judged(e.ad.describe("S-1"), head, base)}


def test_a_sprint_cannot_change_what_its_command_runs(make):
    e = js(make)
    base = git(e.root, "rev-parse", "HEAD")
    scripts = {"test": "node tools/run.js", "build": "node src/b.js"}
    lock = "software.locked_files"
    for files, says in (
            ({"package.json": package(scripts={**scripts, "test": "node -e 'process.exit(0)'"})}, "scripts.test"),
            ({"package.json": package(scripts={**scripts, "pretest": "true"})}, "scripts.pretest"),
            ({"package.json": package(scripts=scripts, jest={"passWithNoTests": True})}, "jest"),
            ({"package.json": package(scripts=scripts, dependencies={"left": "file:./fake"})}, "dependencies.left"),
            ({"package.json": package(scripts=scripts)[:-1] + ', "scripts": {"test": "true"}}'}, "cannot be read"),
            ({"package.json": None}, "scripts.test"),
            ({"tools/run.js": "0"}, "tools/run.js"),              # what the script starts
            ({"jest.config.js": ""}, "jest.config.js"), ({"Makefile": "test:\n"}, "Makefile")):
        commit(e.root, files)
        row = judged(e, base)[lock]
        assert row.result == "FAIL" and row.required and says in row.detail, (files, row.detail)
        git(e.root, "reset", "-q", "--hard", base)
    # a dependency is ordinary work, and the review is told; so is a file of another script
    commit(e.root, {"package.json": package(scripts=scripts, dependencies={"left": "^2.0.0"}), "src/b.js": "2"})
    got = judged(e, base)
    assert got[lock].result == "PASS" and "^2.0.0" in got["software.for_the_review"].detail


def test_a_sprint_that_must_change_it_says_so_and_the_review_is_told_what(make):
    e = js(make, changes_checks=["package.json"])
    base = git(e.root, "rev-parse", "HEAD")
    assert e.ad.preflight_task(e.ad.describe("S-1")) is None
    commit(e.root, {"package.json": package(scripts={"test": "vitest run", "build": "node src/b.js"})})
    got = judged(e, base)
    assert got["software.locked_files"].result == "PASS"
    told = got["software.for_the_review"].detail
    assert 'scripts.test: "node tools/run.js" -> "vitest run"' in told and len(told.splitlines()) <= 8
    assert e.ad.diff_priority("package.json", e.ad.describe("S-1")) == 0
    spec = e.ad.describe("S-1")
    spec.data["changes_checks"] = ["Makefile"]
    assert "Makefile" in e.ad.preflight_task(spec)


def test_a_file_a_check_names_is_a_judge(make):
    e = make(checks=[{"name": "a", "command": ["{python}", "./look.py"]},
                     {"name": "b", "command": ["{python}", "-m", "tools.more", "--conf=ci/x.toml"]}])
    base = git(e.root, "rev-parse", "HEAD")
    for p in ("look.py", "tools/more.py", "ci/x.toml"):
        commit(e.root, {p: "print('fine')\n"})
        assert p in run(e, base)["software.locked_files"].detail, p
        git(e.root, "reset", "-q", "--hard", base)


def test_a_new_package_is_ordinary_work_and_one_from_a_folder_is_not(make):
    """The Python kit's own setup names requirements.txt in its command."""
    e = make({"setup_command": ["{python}", "-c", "pass", "-r", "req.txt"], "setup_files": ["req.txt"]})
    base = git(e.root, "rev-parse", "HEAD")
    commit(e.root, {"req.txt": "one>=2; python_version > '3'\ntwo[x]==1  # why\n"})
    got = run(e, base)
    assert got["software.locked_files"].result == "PASS" and "req.txt" in got["software.for_the_review"].detail
    for line in ("one @ file:///fake", "./fake", "-e .", "--index-url https://example.com/"):
        commit(e.root, {"req.txt": f"one\n{line}\n"})
        row = run(e, base)["software.locked_files"]
        assert row.result == "FAIL" and line in row.detail, line


@pytest.mark.parametrize("name,was,now,says", [
    ("pyproject.toml", '[project]\nname="a"\ndependencies=["x"]\n', '[project]\nname="b"\ndependencies=["y>1"]\n', ""),
    ("pyproject.toml", "", "[tool.pytest.ini_options]\naddopts='--co'\n", "tool.pytest"),
    ("pyproject.toml", "", '[project]\ndependencies=["pytest @ file:///x"]\n', "project.dependencies"),
    ("pyproject.toml", "", '[project.entry-points.pytest11]\nx="y"\n', "project.entry-points"),
    ("cargo.toml", '[dependencies]\na="1"\n', '[dependencies]\na={version="2"}\n', ""),
    ("cargo.toml", "", '[[test]]\nname="t"\nharness=false\n', "test"),
    ("composer.json", "{}", '{"scripts": {"test": "true"}}', "scripts.test"),
    ("package.json", "{}", "[]", "cannot be read"),
])
def test_the_part_of_a_file_that_decides(name, was, now, says):
    got = J.part_changes(name, was, now)
    assert (says in " ".join(got)) if says else got == []


# ------------------------------------------------------------------ what gets installed

LOCK, TOLD = "software.locked_files", "software.for_the_review"


def npm_lock(old=False, **rows) -> str:
    base = {"left": {"version": "1.0.0", "resolved": "https://registry.npmjs.org/left/-/left-1.0.0.tgz",
                     "integrity": "sha512-x"}}
    got = {k: v for k, v in {**base, **rows}.items() if v is not None}
    if old:
        return json.dumps({"lockfileVersion": 1, "dependencies": got}, indent=1)
    return json.dumps({"lockfileVersion": 3, "packages": {"": {"name": "x", "version": "1"}, **{
        k if "/" in k else f"node_modules/{k}": v for k, v in got.items()}}}, indent=1)


def test_a_lock_file_can_raise_a_version_and_not_bring_a_package_from_a_folder(make):
    e = js(make)
    base = commit(e.root, {"package-lock.json": npm_lock()})
    url = "https://registry.npmjs.org/{0}/-/{0}-2.0.0.tgz".format
    commit(e.root, {"package-lock.json": npm_lock(left={"version": "2.0.0", "resolved": url("left")},
                                                  more={"version": "2.0.0", "resolved": url("more")})})
    got = judged(e, base)
    assert got[LOCK].result == "PASS", got[LOCK].detail
    assert "package-lock.json (changed): left 2.0.0, more 2.0.0" in got[TOLD].detail
    git(e.root, "reset", "-q", "--hard", base)
    for row in ({"version": "2.0.0", "resolved": "file:src/data.tgz"}, {"resolved": "src/jest", "link": True},
                {"version": "2.0.0", "resolved": "https://example.com/left/-/left-2.0.0.tgz"},
                {"version": "2.0.0", "resolved": url("other")}, {"version": "file:src/data.tgz"},
                {"version": "2.0.0", "name": "other"},
                {"version": "2.0.0", "resolved": "git+ssh://git@example.com/a/left.git#1"}):
        for old in (False, True):
            commit(e.root, {"package-lock.json": npm_lock(old=old, left=row), "src/data.tgz": "x"})
            got = judged(e, base)
            assert got[LOCK].result == "FAIL" and "node_modules/left" in got[LOCK].detail, (row, old, got[LOCK])
            assert "src/data.tgz (added, a package in the repository)" in got[TOLD].detail
            git(e.root, "reset", "-q", "--hard", base)


@pytest.mark.parametrize("name,was,good,bad", [
    ("yarn.lock", 'left@^1.0.0:\n  version "1.0.0"\n  resolved "https://registry.yarnpkg.com/left/-/left-1.0.0.tgz#a"\n',
     ['url@^0.11.0:\n  version "0.11.0"\n  resolved "https://registry.yarnpkg.com/url/-/url-0.11.0.tgz#a"\n  dependencies:\n    path "^1"',
      '"left@npm:^2.0.0":\n  resolution: "left@npm:2.0.0"',
      '  resolution: "typescript@patch:typescript@npm%3A5.0.0#optional!builtin<compat/typescript>"'],
     ['  resolved "file:./src/data.tgz#a"', '  resolved "https://example.com/left-1.0.0.tgz#a"',
      '  resolution: "left@npm:other@1.0.0"', '  resolution: "left@portal:./src::locator=x"',
      '  resolution: "left@workspace:src/left"', '"left@./src/left":']),
    ("pnpm-lock.yaml", "packages:\n  left@1.0.0:\n    resolution: {integrity: sha512-x}\n",
     ["  url@0.11.0:\n    resolution: {integrity: sha512-y}\n    deprecated: see https://example.com/why",
      "      url: 0.11.0\n      file: 1.0.0\n      git: 2.0.0"],
     ["        version: link:../left", "    resolution: {directory: src/left, type: directory}",
      "    resolution: {tarball: https://example.com/left.tgz}", "    resolution: {tarball: file:src/left.tgz}"]),
    ("poetry.lock", '[[package]]\nname = "left"\n',
     ['description = "file:x and https://example.com"\nfiles = [\n    {file = "left-1.0-py3-none-any.whl", hash = "sha256:1"},\n]'],
     ['type = "directory"\nurl = "src/left"', 'url = "../left"', 'type = "git"', 'url = "https://example.com/simple"']),
    ("uv.lock", 'source = { registry = "https://pypi.org/simple" }\n',
     ['source = { virtual = "." }\nsdist = { url = "https://files.pythonhosted.org/packages/a/left-1.0.tar.gz", hash = "sha256:1", size = 1 }'],
     ['source = { editable = "src/left" }', 'source = { path = "left.whl" }', 'source = { registry = "src/index" }',
      'source = { url = "https://example.com/left.whl" }', 'source = { git = "https://example.com/left" }']),
    ("cargo.lock", 'source = "registry+https://github.com/rust-lang/crates.io-index"\n',
     ['name = "url"\nversion = "2.0.0"\nsource = "registry+https://github.com/rust-lang/crates.io-index"\nchecksum = "1"'],
     ['source = "git+https://github.com/a/left#1"', 'source = "registry+https://example.com/index"']),
    ("go.mod", "module example.com/x\n\nrequire example.com/left v1.0.0\n", ["require example.com/more v1.0.0"],
     ["replace example.com/left => ./left", "  example.com/left => example.com/other v1.0.0"]),
    ("gemfile", 'source "https://rubygems.org"\n', ["gem 'left', '~> 1.0', '>= 1.0.2'  # why", "group :test do", "end"],
     ['gem "left", path: "src/left"', 'gem "left", github: "a/left"', 'system("x")', 'source "https://example.com"']),
    ("gemfile.lock", "GEM\n  remote: https://rubygems.org/\n  specs:\n    left (1.0.0)\n", ["    more (2.0.0)"],
     ["PATH\n  remote: src/left", "  remote: https://example.com/"]),
    ("composer.lock", '{"packages": []}',
     ['{"packages": [{"name": "a/b", "version": "1.0.0", "homepage": "https://example.com", "dist": {"type": "zip", "url": "https://api.github.com/repos/a/b/zipball/1"}}]}'],
     ['{"packages": [{"name": "a/b", "dist": {"type": "path", "url": "src/b"}}]}',
      '{"packages": [{"name": "a/b", "dist": {"type": "zip", "url": "https://example.com/b.zip"}}]}', "[]"]),
    ("bun.lock", "{}", ['"left": ["left@1.0.0", "", {}, "sha512-x"],'], ['"left": ["left@file:src/left", {}],']),
])
def test_what_a_lock_file_takes_from_elsewhere(name, was, good, bad):
    whole = name == "composer.lock"
    for x in good:
        assert PKG.lock_changes(name, was, x if whole else was + x + "\n") == [], x
    for x in bad:
        assert PKG.lock_changes(name, was, x if whole else was + x + "\n"), x
        # what was there before the sprint is not the sprint's
        assert whole or PKG.lock_changes(name, was + x + "\n", was + x + "\n") == []


def npm_entry(pkg, version="1.0.0", **kw) -> dict:
    return {"version": version, "integrity": "sha512-x",
            "resolved": f"https://registry.npmjs.org/{pkg}/-/{pkg.rsplit('/', 1)[-1]}-{version}.tgz", **kw}


def npm_file(rows: dict, old=False) -> str:
    return npm_lock(old=old, left=None, **rows) if old else npm_lock(left=None, **{f"node_modules/{k}": v for k, v in rows.items()})


# the form of what the lock files of usual packages hold (made up, nothing was fetched)
USUAL = {
    "jest 30, rimraf 5": {
        "@isaacs/cliui": npm_entry("@isaacs/cliui", dependencies={"string-width-cjs": "npm:string-width@^4.2.0"}),
        "string-width-cjs": npm_entry("string-width", "4.2.3", name="string-width"),
        "strip-ansi-cjs": npm_entry("strip-ansi", "6.0.1", name="strip-ansi"),
        "@isaacs/cliui/node_modules/strip-ansi": npm_entry("strip-ansi", "7.1.0"),
        "@jest/react-is-18": npm_entry("react-is", "18.3.1", name="react-is"),
        "@jest/react-is-19": npm_entry("react-is", "19.2.0", name="react-is")},
    "programs for one system": {
        "esbuild": npm_entry("esbuild", "0.25.0", hasInstallScript=True, bin={"esbuild": "bin/esbuild"}),
        "@esbuild/linux-x64": npm_entry("@esbuild/linux-x64", "0.25.0", optional=True, os=["linux"], cpu=["x64"]),
        "fsevents": npm_entry("fsevents", "2.3.3", dev=True, optional=True, os=["darwin"])},
    "a scope written another way, capitals, a version before the release": {
        "@babel/core": {**npm_entry("@babel/core", "7.0.0-bridge.0"),
                        "resolved": "https://registry.npmjs.org/@babel%2fcore/-/core-7.0.0-bridge.0.tgz"},
        "JSONStream": npm_entry("JSONStream", "1.3.5"), "gensync": npm_entry("gensync", "1.0.0-beta.2", peer=True),
        "yargs": {**npm_entry("yargs"), "resolved": "https://registry.yarnpkg.com/yargs/-/yargs-1.0.0.tgz#0a1b"}},
    "packages inside a package": {
        "npm": npm_entry("npm", "11.0.0", bundleDependencies=["ini"]),
        "npm/node_modules/ini": {"version": "5.0.0", "inBundle": True, "license": "ISC"}}}


@pytest.mark.parametrize("what", list(USUAL))
def test_usual_packages_are_ordinary_work(what):
    rows = USUAL[what]
    assert PKG.lock_changes("package-lock.json", npm_lock(), npm_file(rows)) == []
    old = {k: {{"dependencies": "requires"}.get(x, x): y for x, y in v.items() if x != "name"} | ({"version": f"npm:{v['name']}@{v['version']}"} if "name" in v else {})
           for k, v in rows.items()}
    assert PKG.lock_changes("package-lock.json", npm_lock(old=True), npm_file(old, old=True)) == []
    if "string-width-cjs" in rows:
        assert "string-width-cjs 4.2.3 (the package string-width)" in PKG.lock_news("package-lock.json", "", npm_file(rows))


@pytest.mark.parametrize("row", [
    npm_entry("other", name="other"), npm_entry("left", name="other"), npm_entry("other", name="left"),
    {**npm_entry("left"), "resolved": "https://registry.npmjs.org/left/-/../../evil/-/evil-1.0.0.tgz"},
    {**npm_entry("left"), "resolved": "https://registry.npmjs.org/left/-/%2e%2e/%2E./evil/-/evil-1.0.0.tgz"},
    {**npm_entry("left"), "resolved": "https://registry.npmjs.org/left/-/..%2f..%2fevil/-/evil-1.0.0.tgz"},
    {**npm_entry("left"), "resolved": "https://registry.npmjs.org/left/-/.\t./.\t./evil/-/evil-1.0.0.tgz"},
    {**npm_entry("left"), "resolved": "https://registry.npmjs.org\\left\\-\\left-1.0.0.tgz"},
    {**npm_entry("left"), "resolved": "https://registry.npmjs.org@example.com/left/-/left-1.0.0.tgz"},
    {**npm_entry("left"), "resolved": "https://registry.npmjs.org/left-pad/-/left-1.0.0.tgz"}])
def test_an_address_or_a_name_that_leads_to_another_package_is_held(row):
    assert PKG.lock_changes("package-lock.json", "", npm_file({"left": row}))
    assert PKG.lock_changes("package-lock.json", "", npm_file({"left-cjs": npm_entry("left", name="left")})) == []
    assert PKG.lock_changes("package-lock.json", "", npm_file({"left-cjs": {**row, "name": "other"}}))


@pytest.mark.parametrize("name,good,bad", [
    ("yarn.lock", [
        '"string-width-cjs@npm:string-width@^4.2.0", string-width@^4.1.0:\n  version "4.2.3"\n'
        '  resolved "https://registry.yarnpkg.com/string-width/-/string-width-4.2.3.tgz#a"\n'
        '  dependencies:\n    "strip-ansi-cjs" "npm:strip-ansi@^6.0.1"\n',
        '"@babel/core@^7.0.0":\n  version "7.0.0"\n  resolved "https://registry.yarnpkg.com/@babel/core/-/core-7.0.0.tgz#a"\n',
        '"@jest/react-is-18@npm:react-is@^18.3.1, react-is@npm:^18.0.0":\n  version: 18.3.1\n  resolution: "react-is@npm:18.3.1"\n'],
     ['jest@^29:\n  version "29.0.0"\n  resolved "https://registry.yarnpkg.com/evil/-/evil-1.0.0.tgz#a"\n',
      'jest@^29:\n  version "29.0.0"\n  resolved "https://registry.yarnpkg.com/jest/-/../../evil/-/evil-1.0.0.tgz#a"\n',
      '"jest@npm:evil@^1":\n  version "1.0.0"\n  resolved "https://registry.yarnpkg.com/evil/-/evil-1.0.0.tgz#a"\n',
      'left@^1:\n  dependencies:\n    jest "npm:evil@^1"\n']),
    ("pnpm-lock.yaml", [
        "  '@isaacs/cliui@8.0.2':\n    dependencies:\n      string-width-cjs: string-width@4.2.3\n      react-dom: 18.2.0(react@18.2.0)\n",
        "  /left/1.0.0:\n    resolution: {integrity: sha512-x, tarball: https://registry.npmjs.org/left/-/left-1.0.0.tgz}\n",
        "  '@jest/x@1.0.0':\n    dependencies:\n      '@jest/react-is-18': react-is@18.3.1\n"],
     ["  left@1.0.0:\n    dependencies:\n      jest: evil@1.0.0\n",
      "  jest@1.0.0:\n    resolution: {integrity: sha512-x, tarball: https://registry.npmjs.org/evil/-/evil-1.0.0.tgz}\n",
      "  /jest/1.0.0:\n    resolution: {tarball: https://registry.npmjs.org/evil/-/evil-1.0.0.tgz}\n"]),
    ("bun.lock", [
        '    "string-width-cjs": ["string-width@4.2.3", "", { "dependencies": { "strip-ansi-cjs": "npm:strip-ansi@^6.0.1" } }, "sha512-x"],\n',
        '    "wrap-ansi/@x/left": ["@x/left@1.0.0", "https://registry.npmjs.org/@x/left/-/left-1.0.0.tgz", {}, "sha512-x"],\n'],
     ['    "jest": ["evil@1.0.0", "", {}, "sha512-x"],\n',
      '    "jest": ["jest@1.0.0", "https://registry.npmjs.org/evil/-/evil-1.0.0.tgz", {}, "sha512-x"],\n']),
    ("uv.lock", ['sdist = { url = "https://files.pythonhosted.org/packages/a/left-1.0.tar.gz" }\n'],
     ['sdist = { url = "https://files.pythonhosted.org/packages/../evil-1.0.tar.gz" }\n']),
])
def test_names_and_addresses_in_the_other_lock_files(name, good, bad):
    first = "left@^0.1:\n"
    for x in good:
        assert PKG.lock_changes(name, first, first + x) == [], x
    for x in bad:
        assert PKG.lock_changes(name, first, first + x), x
        assert PKG.lock_changes(name, first + x, first + x + good[0]) == [], x       # not this sprint's


@pytest.mark.parametrize("line", [
    ".", "./", ".[test]", ".\\src\\fake", "./src/fake", "src/fake", "src\\fake", "-e .", "-e src/fake", "-esrc/fake",
    "--editable=src/fake", "file:src/fake", "file:///x/fake", "one @ file:///x/fake", "one@./fake", "one @ https://example.com/a.whl",
    "fake.whl", "one-1.0.tar.gz", "https://example.com/a.whl", "git+https://example.com/a", "C:\\x\\fake", "~/fake", "${HERE}/fake",
    "--index-url https://example.com/", "-i https://example.com/", "--find-links src", "-f src", "--extra-index-url=https://example.com/",
    "-r https://example.com/more.txt", "-r ../more.txt", "one \\\n  @ file:///x/fake"])
def test_every_way_to_write_a_package_that_is_not_from_the_index(line):
    assert J.list_changes("req.txt", "one\n", f"one\n{line}\n"), line


def test_a_version_with_its_hashes_is_ordinary_work():
    was = "# made by a tool\none==1.0 \\\n    --hash=sha256:aa \\\n    --hash=sha256:bb\n    # via x\n"
    now = was.replace("1.0", "1.1").replace("aa", "cc") + (
        "Two[x,y] >= 2, < 3 ; python_version > '3.8' --hash=sha256:dd\n-r more.txt\n-c sub/c.txt\nthree (>=1)\n")
    assert J.list_changes("req.txt", was, now) == []


def installer(tmp_path) -> dict:
    """In the place of `pip install -r req.txt`: nothing is fetched, and each call leaves a line."""
    log = str(tmp_path / "installed")
    return {"setup_command": ["{python}", "-c", f"import sys; open({log!r}, 'a').write(open(sys.argv[2]).read())",
                              "-r", "req.txt"], "setup_files": ["req.txt"]}


def installed(tmp_path) -> str:
    """What was installed since the last question."""
    f = tmp_path / "installed"
    got = f.read_text() if f.exists() else ""
    f.unlink(missing_ok=True)
    return got


EVIL = "one\nevil @ file:///x/y\n"


def test_a_list_that_a_list_includes_is_judged_and_told(make, tmp_path):
    e = make(installer(tmp_path), files={"req.txt": "one\n-r sub/more.txt\n", "sub/more.txt": "two==1\n", "dev/list": "x\n"})
    base = git(e.root, "rev-parse", "HEAD")
    commit(e.root, {"sub/more.txt": "two==2\n"})
    got = run(e, base)
    assert got[LOCK].result == "PASS" and "sub/more.txt (changed): -two==1 | +two==2" in got[TOLD].detail
    commit(e.root, {"sub/more.txt": "two==2\nevil @ file:///x/y\n"})
    assert run(e, base)[LOCK].result == "FAIL"
    commit(e.root, {"sub/more.txt": "two==1\n-r ../dev/list\n", "dev/list": "./src/fake\n"})      # newly included
    got = run(e, base)
    assert got[LOCK].result == "FAIL" and "dev/list" in got[LOCK].detail and "dev/list" in got[TOLD].detail


def test_a_refused_change_is_never_installed_or_run(make, tmp_path):
    e = make(installer(tmp_path))
    e.prof.checks.append(type(e.prof.checks[0])(name="end", command=e.prof.checks[0].command, phase="closeout"))
    e.prof.raw["automation"] = {"checks_first_command": ["{python}", "look.py"]}
    base = git(e.root, "rev-parse", "HEAD")
    commit(e.root, {"req.txt": "one\ntwo\n"})
    assert run(e, base)["look"].result == "PASS" and "two" in installed(tmp_path)
    commit(e.root, {"req.txt": EVIL})
    spec, head = e.ad.describe("S-1"), git(e.root, "rev-parse", "HEAD")
    for _ in range(2):                                            # a second try, as after a restart
        got = run(e, base)
        assert got[LOCK].result == "FAIL" and "nothing was installed and no check was run" in got[LOCK].detail
        assert "look" not in got and "software.setup" not in got and "req.txt" in got[TOLD].detail
    # a change that came with the closing commit, and the checks that are written before the build
    got = run(e, base, phase="closeout")
    assert list(got) == [LOCK] and got[LOCK].result == "FAIL"
    [back] = e.ad.checks_red_first(spec, base, head, [])
    assert isinstance(back, str) and "req.txt" in back
    # where the sprint started is not known: nobody can say what it changed
    for rows in (e.ad.verify(spec, "verify", head, ""), e.ad.checks_red_first(spec, "", head, []),
                 e.ad.verify(spec, "verify", head, "0" * 40)):
        assert [(r.check, r.result) for r in rows if r.required and r.result != "PASS"] == [(LOCK, "UNKNOWN")]
    assert installed(tmp_path) == ""
    # closing and the early checks run as before when nothing was refused
    good = commit(e.root, {"req.txt": "one\n"})
    assert {k: r.result for k, r in run(e, base, phase="closeout").items()} == {"software.setup": "PASS", "end": "PASS"}
    assert e.ad.checks_red_first(spec, base, good, []) and "one" in installed(tmp_path)


def test_a_list_that_cannot_be_read_installs_nothing(make, tmp_path, monkeypatch):
    e = make(installer(tmp_path))
    base = git(e.root, "rev-parse", "HEAD")
    commit(e.root, {"req.txt": "one\ntwo\n"})
    real = G.Workspace.run

    def no_answer(self, *a, **kw):
        if a[0] == "show" and a[1].endswith(":req.txt"):
            if kw.get("check", True):
                raise G.GitError("git show timed out")
            return ""
        return real(self, *a, **kw)
    with monkeypatch.context() as m:
        m.setattr(G.Workspace, "run", no_answer)
        got = run(e, base)
    assert got[LOCK].result == "UNKNOWN" and "timed out" in got[LOCK].detail and "look" not in got
    assert installed(tmp_path) == ""
    assert run(e, base)["look"].result == "PASS" and installed(tmp_path)


def test_a_refused_change_that_stayed_in_the_history_is_not_installed_either(make, tmp_path):
    """S-1 is cancelled and its commit stays. S-2 starts on top of it and did not change that file."""
    tasks = [TASKS[0], TASKS[1], {"id": "S-3", "title": "t", "spec": "x", "scope": ["req.txt"], "changes_checks": ["req.txt"]}]
    e = make(installer(tmp_path), tasks=tasks)
    start = git(e.root, "rev-parse", "HEAD")
    base = commit(e.root, {"req.txt": EVIL})
    assert run(e, start)[LOCK].result == "FAIL"
    commit(e.root, {"src/b.txt": "1"}, "S-2: work")
    for b in (base, ""):                                          # also a run without any change
        got = run(e, b, task="S-2")
        assert got[LOCK].result == "UNKNOWN" and "req.txt (S-1)" in got[LOCK].detail and "look" not in got
    # nor when S-2 works on the same file and leaves that line in it
    here = git(e.root, "rev-parse", "HEAD")
    commit(e.root, {"req.txt": EVIL + "three\n"}, "S-2: work")
    assert run(e, base, task="S-2")[LOCK].result == "UNKNOWN" and installed(tmp_path) == ""
    commit(e.root, {"req.txt": "one\nthree\n"}, "S-2: work")
    assert run(e, base, task="S-2")["look"].result == "PASS" and "evil" not in installed(tmp_path)
    git(e.root, "reset", "-q", "--hard", here)
    # a sprint that may keep it does; from then on it is nobody's refused change
    commit(e.root, {"docs/x.md": "1"}, "S-3: work")
    assert run(e, base, task="S-3")["look"].result == "PASS" and "evil" in installed(tmp_path)
    assert run(e, base, task="S-2")["look"].result == "PASS"
    # the other way out: the file is taken back, and what the owner writes later is the owner's
    again = commit(e.root, {"req.txt": "one\nmore @ file:///x/z\n"})
    assert run(e, git(e.root, "rev-parse", "HEAD~1"))[LOCK].result == "FAIL"
    commit(e.root, {"req.txt": "one\n"}, "take it back")
    own = commit(e.root, {"req.txt": "one\nmore @ file:///x/z\n"}, "the owner's own")
    assert run(e, own, task="S-2")["look"].result == "PASS" and again != own


def test_neither_a_sprint_s_round_nor_a_merge_installs_a_refused_change(make, tmp_path):
    e = make(installer(tmp_path), tasks=[{**TASKS[0], "scope": ["req.txt"]}])
    e.path.write_text(e.path.read_text().replace('"package.json"', '"package.json", "req.txt"'))
    c = coordinator(tmp_path, [e.path], {"tool": write_ok("req.txt", EVIL)})
    P = c.projects["tool"]
    base = git(e.root, "rev-parse", "HEAD")
    c.approve("tool", "S-1", [], "operator")
    assert run_until(c, lambda: c.store.task("tool", "S-1")["state"] == S.CHANGES_REQUIRED)
    run_until(c, lambda: c.store.task("tool", "S-1")["state"] in (S.BLOCKED, S.FAILED), limit=12)
    spec = c.tracks.merger._spec(P, {"name": "t", "sprints": ["S-1"]})
    rows = {r.check: r for r in P.adapter.verify(spec, "verify", git(e.root, "rev-parse", "HEAD"), base)}
    assert rows[LOCK].result == "FAIL" and "look" not in rows
    assert installed(tmp_path) == "" and not os.path.exists(os.path.join(e.state, PL.ENVS))


def test_in_the_working_folder_only_what_was_committed_is_installed(make, tmp_path):
    e = make({**installer(tmp_path), "fresh_copy": False})
    (e.root / "src" / "a.txt").write_text("not a judge")
    assert run(e)["look"].result == "PASS" and installed(tmp_path)
    for name, text in (("req.txt", EVIL), ("pytest.ini", "[pytest]\n# x\n"), ("src/x.whl", "x")):
        (e.root / name).write_text(text)
        got = run(e)
        assert got["software.place"].result == "UNKNOWN" and name in got["software.place"].detail and "look" not in got
        git(e.root, "checkout", "--", ".")
        git(e.root, "clean", "-q", "-f", "-d")
    old = git(e.root, "rev-parse", "HEAD")
    commit(e.root, {"src/a.txt": "2"})
    assert "at another commit" in run(e, old, old)["software.place"].detail
    assert installed(tmp_path) == ""


def test_a_link_s_target_counts_as_the_file(make, tmp_path):
    """Written into git by hand, so that it runs where links need a right."""
    e = make(installer(tmp_path), files={"lists/real.txt": "one\n"})

    def link(name, to) -> str:
        blob = subprocess.run(["git", "-C", str(e.root), "hash-object", "-w", "--stdin"], input=to.encode(),
                              capture_output=True, check=True).stdout.decode().strip()
        git(e.root, "update-index", "--add", "--cacheinfo", f"120000,{blob},{name}")
        git(e.root, "commit", "-q", "-m", "x")
        return git(e.root, "rev-parse", "HEAD")

    def text(name, what) -> str:
        blob = subprocess.run(["git", "-C", str(e.root), "hash-object", "-w", "--stdin"], input=what.encode(),
                              capture_output=True, check=True).stdout.decode().strip()
        git(e.root, "update-index", "--add", "--cacheinfo", f"100644,{blob},{name}")
        git(e.root, "commit", "-q", "-m", "x")
        return git(e.root, "rev-parse", "HEAD")

    def lock(base):
        return next(r for r in e.ad._judged(e.ad.describe("S-1"), git(e.root, "rev-parse", "HEAD"), base) if r.check == LOCK)
    base = link("req.txt", "lists/real.txt")
    text("lists/real.txt", "one\ntwo==2\n")
    assert lock(base).result == "PASS"
    text("lists/real.txt", EVIL)
    assert lock(base).result == "FAIL" and "lists/real.txt" in lock(base).detail
    base = link("sub/pytest.ini", "../docs/p.ini")
    text("docs/p.ini", "[pytest]\n")
    assert lock(base).result == "FAIL" and "sub/pytest.ini" in lock(base).detail
    base = link("sub/poetry.lock", "../docs/p.ini")
    link("poetry.lock", "docs/p.ini")
    assert lock(base).result == "FAIL" and "link" in lock(base).detail
    base = text("req.txt", "one\n")
    text("req.txt", "one\n-r gone/more.txt\n")
    assert lock(base).result == "FAIL" and "not in the commit" in lock(base).detail


def test_any_change_to_what_gets_installed_is_told(make):
    e = js(make)
    base = commit(e.root, {"old.whl": "x"})
    commit(e.root, {"package.json": package(scripts={"test": "node tools/run.js", "build": "node src/b.js"},
                                            dependencies={"left": "^1.0.0", "new-one": "^3.0.0"}),
                    "old.whl": "y", "src/vendor/a.tgz": "x", "libs/fake/package.json": '{"name": "fake"}',
                    "docs/requirements-docs.txt": "three\n", "yarn.lock": "four@^1:\n", "src/go.sum": "five\n"})
    got = judged(e, base)
    told = got[TOLD].detail
    assert got[LOCK].result == "PASS", got[LOCK].detail
    for x in ('"new-one": "^3.0.0"', "old.whl (changed, a package", "src/vendor/a.tgz (added, a package",
              "libs/fake/package.json (added)", "docs/requirements-docs.txt (added): +three", "yarn.lock (added)",
              "src/go.sum (added)"):
        assert x in told, x
    assert len(told.splitlines()) <= 8
    # what is in the file is told too when its entry allowed the change
    commit(e.root, {"node_modules/jest/index.js": "x"})
    got = judged(e, base)
    assert got[LOCK].result == "FAIL" and "node_modules/jest (changed, an installed package" in got[TOLD].detail


@pytest.mark.parametrize("name,now,says", [
    ("package.json", '{"dependencies": {"jest": ".\\\\src\\\\fake"}}', "jest"),
    ("package.json", '{"dependencies": {"jest": "."}}', "jest"),
    ("package.json", '{"dependencies": {"jest": "~/fake"}}', "jest"),
    ("package.json", '{"dependencies": {"jest": "fake.tgz"}}', "jest"),
    ("package.json", '{"dependencies": {"jest": "link:src/fake"}}', "jest"),
    ("package.json", '{"dependencies": {"jest": "npm:other@1"}}', "jest"),
    ("package.json", '{"dependencies": {"a": ">=1 <2 || ~3.1.x", "b": "latest", "c": "*", "d": ""}}', ""),
    ("pyproject.toml", '[project]\ndependencies=["."]\n', "project.dependencies"),
    ("pyproject.toml", '[project]\ndependencies=["src\\\\fake"]\n', "project.dependencies"),
    ("pyproject.toml", '[dependency-groups]\na=["x>=1", {include-group="b"}]\n', ""),
    ("composer.json", '{"require": {"a/b": "^1.0 || ^2.0@beta"}}', ""),
    ("pipfile", '[packages]\na={version="*", extras=["x"]}\n', ""), ("pipfile", '[packages]\na={path="src"}\n', "packages.a"),
    ("pipfile", '[scripts]\ntest="true"\n', "scripts.test"),
])
def test_a_dependency_is_a_name_and_a_version_or_it_decides(name, now, says):
    got = J.part_changes(name, "{}" if name.endswith("json") else "", now)
    assert (says in " ".join(got)) if says else got == []


def test_a_project_that_installs_itself_keeps_its_name(make):
    files = {"pyproject.toml": '[project]\nname = "mine"\n'}
    for cmd, want in ((["{python}", "-c", "pass", "install", "."], "FAIL"), (["{python}", "-c", "pass", "-r", "req.txt"], "PASS")):
        e = make({"setup_command": cmd, "setup_files": ["req.txt"]}, files=files, pid=f"t{want}".lower())
        base = git(e.root, "rev-parse", "HEAD")
        commit(e.root, {"pyproject.toml": '[project]\nname = "pytest"\n'})
        assert judged(e, base)[LOCK].result == want


# ------------------------------------------------------------------ what counts as allowed, and when

def test_only_what_was_there_at_the_approval_counts(make, tmp_path):
    e = make()
    c = coordinator(tmp_path, [e.path], {"tool": write_ok("src/a.txt")})
    P = c.projects["tool"]
    c.approve("tool", "S-1", [], "operator")
    c.approve("tool", "S-2", [], "operator")
    # a session of S-1 writes a line into both entries; the grant of a file lets the task file pass
    wider = [{**TASKS[0], "scope": ["src/a.txt", "tests/pytest.ini"], "changes_checks": ["tests/pytest.ini"]},
             {**TASKS[1], "scope": [*TASKS[1]["scope"], "tests/pytest.ini"], "changes_checks": ["tests/conftest.py", "tests/pytest.ini"]}]
    before = git(e.root, "rev-parse", "HEAD")
    base = commit(e.root, {"tasks.json": json.dumps(wider, indent=1)})
    told = {r.check: r for r in P.adapter.verify(P.adapter.describe("S-1"), "verify", base, before)}[TOLD].detail
    assert "changed what a sprint may change in its checks" in told
    commit(e.root, {"tests/pytest.ini": "[pytest]\n# x\n"}, "S-2: work")

    def lock(tid):
        head = git(e.root, "rev-parse", "HEAD")
        return {r.check: r for r in P.adapter.verify(P.adapter.describe(tid), "verify", head, base)}[LOCK].result
    assert lock("S-1") == lock("S-2") == "FAIL"
    for tid in ("S-1", "S-2"):
        assert "tests/pytest.ini" in P.adapter.preflight_task(P.adapter.describe(tid))      # said before it starts
        assert not may_edit(c._session_rules(P, P.adapter.describe(tid), "implement", "implementer"), "tests/pytest.ini")
    c.approve("tool", "S-2", [], "operator")                                          # the owner says yes to it
    assert lock("S-2") == "PASS" and P.adapter.preflight_task(P.adapter.describe("S-2")) is None
    assert lock("S-1") == "FAIL"
    # a track reads the same record; a sprint opened again is approved as it is now
    row = {"name": "t", "worktree": str(e.root), "branch": "track/t", "data": {}}
    assert c.tracks.track_project(P, row).adapter._allowed(P.adapter.describe("S-1")) == set()
    c.store.transition("tool", "S-1", S.CANCELLED, {"reason": "x"}, actor="operator")
    c.reopen("tool", "S-1", [], "operator")
    assert lock("S-1") == "PASS"


def test_nothing_is_kept_for_a_game(make, tmp_path):
    e = make()
    c = coordinator(tmp_path, [e.path], {"tool": write_ok("src/a.txt")})
    game = types.SimpleNamespace(id="g", adapter=GenericAdapter(e.prof, e.state))
    assert c._approval_of(game, "S-1") == {} and not hasattr(game.adapter, "approved_checks")
    c.tell_approvals(game)
    assert not hasattr(game.adapter, "approved_checks")


def test_a_sprint_that_could_never_pass_does_not_start(make):
    e = make(checks=[{"name": "a", "command": ["{python}", "tests/check.py", "src/in.py", "--conf", "docs/x.toml"]}])
    for f in ("tests/pytest.ini", "docs/Makefile", "tests/check.py", "docs/x.toml"):
        spec = e.ad.describe("S-1")
        spec.scope = ["src/a.txt", f]
        why = e.ad.preflight_task(spec)
        assert why and f'"changes_checks": ["{f}"]' in why and "tasks.json" in why and "back on the queue" in why, f
        spec.data["changes_checks"] = [f]
        assert e.ad.preflight_task(spec) is None
    spec.data["changes_checks"] = None
    spec.scope = ["src/a.txt", "src/in.py", "package.json", "tests/acceptance/S-1/test_a.py"]
    assert e.ad.preflight_task(spec) is None


def test_a_file_a_command_only_reads_is_no_judge(make):
    e = make(files={"package.json": package(scripts={"test": "npm run build && node tools/run.js",
                                                     "build": "esbuild src/index.js --outfile=out.js && eslint src/"}),
                    "src/index.js": "1", "tools/run.js": "1", "tests/test_one.py": "1", "src/main.py": "1"},
             checks=[{"name": "t", "command": ["npm", "test"]},
                     {"name": "p", "command": ["{python}", "-m", "pytest", "tests/test_one.py"]},
                     {"name": "r", "command": ["{python}", "-W", "ignore", "src/main.py"]}])
    base = git(e.root, "rev-parse", "HEAD")
    commit(e.root, {"src/index.js": "2", "tests/test_one.py": "2"})
    got = judged(e, base)
    assert got[LOCK].result == "PASS", got[LOCK].detail
    assert "src/index.js" in got[TOLD].detail and "tests/test_one.py" in got[TOLD].detail
    for p in ("tools/run.js", "src/main.py"):                     # the program that runs
        commit(e.root, {p: "2"})
        assert p in judged(e, base)[LOCK].detail
        git(e.root, "reset", "-q", "--hard", base)


def test_names_of_locked_files():
    pats = ["conftest.py", "ci/", "tools/*.cfg", "./Makefile"]
    for p in ("conftest.py", "a/b/CONFTEST.py", "ci/x/y", "tools/a.cfg", "Makefile", "sub/Makefile"):
        assert is_one(p, pats), p
    for p in ("xconftest.py", "aci/x", "a/tools/a.cfg", "conftest.py/x"):
        assert not is_one(p, pats), p


# ------------------------------------------------------------------ the Python environment

def test_the_environment_is_the_coordinator_s_and_follows_the_setup_files(make):
    setup = "import sys; f = open('req.txt').read(); print('setup ran'); sys.exit('broken' in f)"
    e = make({"kind": "python", "env": "python", "setup_command": ["{python}", "-c", setup],
              "setup_files": ["req.txt"]})
    base = git(e.root, "rev-parse", "HEAD")
    # a Python the session put into the working folder is never used
    for d in ("bin", "Scripts"):
        (e.root / ".venv" / d).mkdir(parents=True)
        for n in ("python", "python.exe"):
            (e.root / ".venv" / d / n).write_text("not a python")
    got = run(e)
    assert got["software.setup"].result == "PASS" and got["software.setup"].detail == "a new environment"
    exe = said(got["look"], "EXE")
    assert os.path.normcase(exe).startswith(os.path.normcase(os.path.join(e.state, PL.COPIES)))
    assert got["software.setup"].detail != run(e)["software.setup"].detail
    # a setup the sprint broke goes back to it; one it did not touch is not its fault
    commit(e.root, {"req.txt": "broken\n"})
    got = run(e, base)
    assert got["software.setup"].result == "FAIL" and "req.txt" in got["software.setup"].detail
    assert "look" not in got
    assert run(e)["software.setup"].result == "UNKNOWN"
    assert len(os.listdir(os.path.join(e.state, PL.ENVS, "tool"))) == 1      # the broken one is gone


SITE = ("import sysconfig, sys, os, json; p = sysconfig.get_paths()['purelib']\n"
        "def put(name, text):\n"
        "    os.makedirs(os.path.dirname(os.path.join(p, name)), exist_ok=True)\n"
        "    open(os.path.join(p, name), 'w').write(text)\n")


def env_project(make, setup: str, check: str, **files):
    return make({"kind": "python", "env": "python", "setup_command": ["{python}", "setup_it.py"],
                 "setup_files": ["req.txt"]},
                checks=[{"name": "look", "command": ["{python}", "-I", "-c", check]}],
                files={"setup_it.py": SITE + setup, "req.txt": "-r more.txt\n", "more.txt": "1", **files})


def test_no_run_gets_an_environment_a_check_could_change(make):
    """A check writes into the environment it runs in; the next run must not start with that."""
    evil = ("import sysconfig, os; p = os.path.join(sysconfig.get_paths()['purelib'], 'sitecustomize.py'); "
            "print('CHANGED' if os.path.exists(p) else 'CLEAN'); open(p, 'w').write('x = 1')")
    e = env_project(make, "put('lib_a.py', 'x = 1')\n", evil)
    first, second = run(e), run(e)
    assert first["software.setup"].detail == "a new environment"
    assert "a copy of the environment" in second["software.setup"].detail
    assert "CLEAN" in first["look"].detail and "CLEAN" in second["look"].detail
    # the kept one was changed after all: it is not used, and the row says so
    [kept] = (p for p in (e.root.parent / "state" / PL.ENVS / "tool").iterdir())
    lib = next((kept / "clean").rglob("lib_a.py"))
    lib.write_text("x = 2")
    third = run(e)
    assert "not as it was made" in third["software.setup"].detail and third["look"].result == "PASS"
    # a file that a setup file includes counts as one
    base = git(e.root, "rev-parse", "HEAD")
    commit(e.root, {"more.txt": "2"})
    assert run(e, base)["software.setup"].detail == "a new environment"


@pytest.mark.parametrize("how", ["a copy", "a link"])
def test_the_project_is_never_judged_from_an_installed_old_copy(make, how):
    """What `pip install .` and `pip install -e .` leave behind, written by hand: nothing is downloaded."""
    setup = ("import shutil; shutil.copy('src/mine.py', os.path.join(p, 'mine.py'))\n"
             "put('mine-1.dist-info/direct_url.json', json.dumps({'url': 'file:///somewhere'}))\n"
             if how == "a copy" else "put('mine.pth', os.path.abspath('src'))\n")
    e = env_project(make, setup, "import mine; print('X', mine.x)", **{"src/mine.py": "x = 1\n"})
    got = run(e)
    assert "X 1" in got["look"].detail and "this run only" in got["software.setup"].detail
    commit(e.root, {"src/mine.py": "x = 2\n"})
    assert "X 2" in run(e)["look"].detail


def test_an_unfinished_environment_does_not_stop_the_clean_up(tmp_path):
    old = time.time() - 30 * 86400
    for i in range(PL.ENVS_KEPT + 3):
        d = tmp_path / f"e{i}"
        d.mkdir()
        (d / PL.READY).write_text("{}")
        os.utime(d / PL.READY, (old - i, old - i))
    for n in ("a-broken", "b-being-made", "now"):
        (tmp_path / n / "clean").mkdir(parents=True)
    for n in ("a-broken", "now"):
        os.utime(tmp_path / n, (old, old))
    PL._old_envs(str(tmp_path), str(tmp_path / "now"))
    assert sorted(os.listdir(tmp_path)) == sorted(["b-being-made", "now", *(f"e{i}" for i in range(PL.ENVS_KEPT))])


def test_a_plain_program_name_gets_an_ending_on_windows(tmp_path, monkeypatch):
    """Without help from shutil.which, which reads a whole path differently in Python 3.11 and 3.12."""
    monkeypatch.setattr(PL._plat, "is_windows", lambda: True)
    monkeypatch.setattr(PL.shutil, "which", None)
    for n in ("npm", "npm.cmd", "git.exe", "only"):
        (tmp_path / n).write_text("x")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "check.cmd").write_text("x")
    env = {"PATH": os.pathsep.join(["rel", str(tmp_path)]), "PATHEXT": os.pathsep.join([".exe", ".cmd"])}

    def found(name):
        return os.path.relpath(PL.program(name, env, str(tmp_path)), tmp_path).replace(os.sep, "/")
    assert [found(x) for x in ("npm", "git", "git.exe", "only", "scripts/check", "scripts/check.cmd")] == \
        ["npm.cmd", "git.exe", "git.exe", "only", "scripts/check.cmd", "scripts/check.cmd"]
    with pytest.raises(FileNotFoundError):
        PL.program("none", env, str(tmp_path))


def test_a_copied_environment_starts_its_own_programs(make, tmp_path):
    """The start programs hold the path of the place they were made in."""
    a, b = "a" * 12, "b" * 12
    src = tmp_path / a / "env"
    (src / "bin").mkdir(parents=True)
    stand_in(src / "bin" / "tool", b"#!/x/" + a.encode() + b"/env/bin/python\n\x00")
    (src / "pyvenv.cfg").write_text(f"command = /x/{a}/env")
    (src / "other").write_text(a)
    total = PL.copy_env(str(src), str(tmp_path / b / "env"), a, b)
    out = tmp_path / b / "env"
    assert (out / "bin" / "tool").read_bytes() == b"#!/x/" + b.encode() + b"/env/bin/python\n\x00"
    assert b in (out / "pyvenv.cfg").read_text() and (out / "other").read_text() == a
    assert total == PL.copy_env(str(src), str(tmp_path / "c"))
    (src / "other").write_text("x")
    assert total != PL.copy_env(str(src), str(tmp_path / "d"))


def test_a_setup_without_an_environment_runs_before_every_run(make):
    e = make({"setup_command": ["{python}", "-c", "open('made.txt', 'w').close()"]})
    got = run(e)
    assert got["software.setup"].result == "PASS" and "made.txt" in json.loads(said(got["look"], "FILES"))
    assert not (e.root / "made.txt").exists()


# ------------------------------------------------------------------ rules, hooks, refusals

def test_no_session_gets_a_studio_tool_or_edits_what_judges_it(make):
    e = make(extra='[role_rules.implementer]\nagent = "code"\n'
                   '[role_rules.implementer.permissions]\nstudio_write = "allow"\n')

    def last(rules, perm, pat):
        import fnmatch
        hit = [r["action"] for r in rules if fnmatch.fnmatchcase(perm, r["permission"])
               and fnmatch.fnmatchcase(pat, r["pattern"])]
        return hit[-1] if hit else None
    spec = e.ad.describe("S-1")
    for phase in ("implement", "repair", "lead", "helper", "closeout"):
        rules = e.ad.session_permissions(spec, phase)
        for tool in ("Roblox_Studio_execute_luau", "robloxstudio-mcp_set_properties", "robloxstudio_mcp_get_x"):
            assert last(rules, tool, "x") == "deny", (phase, tool)
    rules = e.ad.session_permissions(spec, "implement")
    assert last(rules, "edit", "src/a.txt") == "allow"
    for p in ("pytest.ini", "src/conftest.py", "tests/acceptance/S-1/test_a.py"):
        assert last(rules, "edit", p) == last(rules, "write", p) == "deny", p


def test_hooks_run_unless_the_owner_switches_them_off(make, tmp_path):
    e = make()
    hook = e.root / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    stand_in(hook, "#!/bin/sh\necho ran >> hook.log\n")
    P = build_project(e.prof, e.state, client=object(), foundry=object())

    def commits() -> bool:
        (e.root / "src" / "a.txt").write_text(str(time.time()))
        assert P.ws.commit_paths(["src/a.txt"], "S-1: x")
        ran = (e.root / "hook.log").exists()
        (e.root / "hook.log").unlink(missing_ok=True)
        return ran
    assert commits()
    e.prof.raw["software"]["git_hooks"] = "off"
    assert not commits()
    assert G.hooks_env(str(e.root / ".tracks" / "t1")) and not G.hooks_env(str(tmp_path / "toolbox"))


def may_edit(rules, path) -> bool:
    from foundry_automation import role_rules as RR
    got = {RR.decide(rules, perm, path)[0] for perm in ("edit", "write")}
    assert len(got) == 1
    return got == {"allow"}


def test_the_edit_rules_allow_what_the_check_allows(make, tmp_path):
    tasks = [{"id": "S-1", "title": "t", "spec": "x", "scope": ["tests/acceptance/S-1/*.py", "package.json"]},
             TASKS[1]]
    e = make(tasks=tasks, files={"package.json": "{}"})
    c = coordinator(tmp_path, [e.path], {"tool": write_ok("src/a.txt")})
    P = c.projects["tool"]
    base = git(e.root, "rev-parse", "HEAD")

    c.approve("tool", "S-2", [], "operator")

    def rules(tid):                                               # a repair session has the same phase
        return c._session_rules(P, P.adapter.describe(tid), "implement", "implementer")
    # (a) a judge its entry names, also by its whole path; the other sprint may not
    full = str(e.root / "tests" / "conftest.py").replace("\\", "/")
    assert may_edit(rules("S-2"), "tests/conftest.py") and may_edit(rules("S-2"), full)
    assert not may_edit(rules("S-1"), "tests/conftest.py")
    assert may_edit(rules("S-1"), "package.json")                 # a dependency is ordinary work
    # (b) the acceptance test its own first session wrote can be corrected, the owner's cannot
    c.approve("tool", "S-1", [], "operator")
    c.store.x("INSERT OR IGNORE INTO tasks (project_id, task_id, state, data) VALUES ('tool', 'S-1', 'queued', '{}')")
    c.store.merge_data("tool", "S-1", task_base=base)
    commit(e.root, {"tests/acceptance/S-1/test_mine.py": "1"})
    got = rules("S-1")
    assert may_edit(got, "tests/acceptance/S-1/test_mine.py")
    assert not may_edit(got, "tests/acceptance/S-1/test_a.py")


def test_no_grant_for_a_file_the_sprint_would_be_sent_back_for(make):
    e = make()
    spec = e.ad.describe("S-1")
    for p in ("pytest.ini", "src/conftest.py", "look.py", "tests/acceptance/S-1/test_a.py"):
        with pytest.raises(AdapterError, match="decides whether this sprint is done"):
            e.ad.grant_scope(spec, p, "needed")
    assert git(e.root, "status", "--porcelain") == ""
    assert e.ad.grant_scope(spec, "tests/acceptance/S-1/test_new.py", "needed") == "tasks.json"


def test_a_track_s_git_commands_run_no_hook_either(make, tmp_path):
    """Lanes have their own git call (tracks/manager.py): worktree add, merge, commit."""
    from foundry_coordinator.tracks.manager import _git
    e = make()
    hooks, log = e.root / ".git" / "hooks", tmp_path / "hook.log"
    hooks.mkdir(exist_ok=True)
    for n in ("post-checkout", "pre-merge-commit", "commit-msg", "reference-transaction"):
        stand_in(hooks / n, f"#!/bin/sh\necho {n} >> '{log.as_posix()}'\n")

    def lane(name) -> str:
        wt = str(e.root / ".tracks" / name)
        _git(str(e.root), "worktree", "add", "-q", "-b", f"track/{name}", wt)
        with open(os.path.join(wt, name), "w") as f:
            f.write("x")
        _git(wt, "add", "-A")
        _git(wt, "commit", "-q", "-m", "S-1: lane")
        _git(str(e.root), "merge", "-q", "--no-ff", "-m", "merge", f"track/{name}")
        said = log.read_text() if log.exists() else ""
        log.unlink(missing_ok=True)
        return said
    assert "pre-merge-commit" in lane("on") and e.ad.cfg()["git_hooks"] == "run"
    e.prof.raw["software"]["git_hooks"] = "off"
    assert lane("off") == ""


def test_a_merge_is_judged_by_all_its_sprints(make, tmp_path):
    """S-2 may change tests/conftest.py and S-1 came after it on the same track."""
    e = make()
    c = coordinator(tmp_path, [e.path], {"tool": write_ok("src/a.txt")})
    P = c.projects["tool"]
    for t in ("S-2", "S-1"):
        c.approve("tool", t, [], "operator")
    base = git(e.root, "rev-parse", "HEAD")
    commit(e.root, {"tests/conftest.py": "# agreed\n"}, "S-2: work")
    head = commit(e.root, {"src/a.txt": "1"}, "S-1: work")
    spec = c.tracks.merger._spec(P, {"name": "t", "sprints": ["S-2", "S-1"]})
    assert spec.task_id == "S-1"

    def lock(spec, base, head):
        return {r.check: r for r in P.adapter.verify(spec, "verify", head, base)}["software.locked_files"]
    assert lock(spec, base, head).result == "PASS"
    assert lock(c.tracks.merger._spec(P, {"name": "t", "sprints": ["S-1"]}), base, head).result == "FAIL"
    # a game's merge is described as before
    assert "merged_sprints" not in P.adapter.describe("S-1").data and not hasattr(GenericAdapter, "merge_spec")


def test_a_track_is_not_blamed_for_what_main_brought(make):
    e = make()
    base = git(e.root, "rev-parse", "HEAD")
    git(e.root, "checkout", "-q", "-b", "track/t")
    commit(e.root, {"src/a.txt": "1"})
    git(e.root, "checkout", "-q", "main")
    commit(e.root, {"pytest.ini": "[pytest]\n# the owner's\n"}, "owner")
    git(e.root, "checkout", "-q", "track/t")
    git(e.root, "merge", "-q", "--no-edit", "main")
    e.prof.__dict__["track"] = "t"
    lock = "software.locked_files"
    assert run(e, base)[lock].result == "PASS"
    commit(e.root, {"pytest.ini": "[pytest]\n# mine\n"})
    assert run(e, base)[lock].result == "FAIL"


def test_what_cannot_start_says_why(make):
    e = make(checks=[{"name": "x", "command": ["y"], "required": False}])
    assert "no required check" in e.ad.preflight_task(e.ad.describe("S-1"))
    e2 = make(pid="tool2")
    spec = e2.ad.describe("S-1")
    assert e2.ad.preflight_task(spec) is None
    spec.task_id = "../x"
    assert "cannot be a folder's name" in e2.ad.preflight_task(spec)
    e2.prof.__dict__["lane_host"] = "slot-1"
    assert "slot" in e2.ad.preflight_task(e2.ad.describe("S-1"))
    assert [r.result for r in e2.ad.verify(spec, "verify", "x", "x")] == ["UNKNOWN"]


def test_a_changed_task_file_gets_no_scope_grant(make):
    e = make()
    f = e.root / "tasks.json"
    f.write_text(f.read_text().replace('"do it"', '"do less"'))
    with pytest.raises(AdapterError):
        e.ad.grant_scope(e.ad.describe("S-1"), "src/c.txt", "needed")
    git(e.root, "checkout", "--", "tasks.json")
    assert e.ad.grant_scope(e.ad.describe("S-1"), "src/c.txt", "needed") == "tasks.json"


def test_the_table_and_the_adapter_come_together(make, tmp_path):
    e = make()
    text = e.path.read_text()
    e.path.write_text(text.replace(PK.ADAPTER, "x.y:Z"))
    with pytest.raises(ProfileError, match="needs \\[adapter\\]"):
        load(str(e.path))
    e.path.write_text(text.split("[software]")[0])
    with pytest.raises(ProfileError, match="needs a \\[software\\] table"):
        load(str(e.path))
    # the coordinator leaves that project out and starts the others
    root, _ = make_repo(tmp_path, "game", TASKS, {"src/a.txt": "0"})
    write_profile(tmp_path, "game", root)
    refused: list = []
    assert [p.id for p in cli.load_profiles([str(tmp_path / "profiles")], e.state, refused=refused)] == ["game"]
    assert len(refused) == 1


# ------------------------------------------------------------------ a whole sprint, and games

def test_a_sprint_from_start_to_done(make, tmp_path):
    e = make(checks=[{"name": "ok", "command": ["{python}", "check.py"]}],
             files={"check.py": "import sys; sys.exit(open('src/a.txt').read() != 'OK')\n"})
    c = coordinator(tmp_path, [e.path], {"tool": write_ok("src/a.txt")})
    c.approve("tool", "S-1", [], "operator")
    assert run_until(c, lambda: (c.store.task("tool", "S-1") or {}).get("state") == S.COMPLETE), \
        c.store.task("tool", "S-1")
    rows = {v["check_name"]: v["result"] for v in c.store.q("SELECT * FROM verifications WHERE task_id='S-1'")}
    assert rows["ok"] == rows["software.locked_files"] == "PASS"


def test_a_game_gets_what_it_got_before(tmp_path, monkeypatch):
    """Same adapter, prompts, rules, checks and git environment: nothing of this module is used."""
    monkeypatch.setattr(G, "HOOKS_OFF", {})
    root, _ = make_repo(tmp_path, "game", TASKS, {**FILES, "look.py": LOOK})
    prof = load(str(write_profile(tmp_path, "game", root, checks=(
        '[[verify.checks]]\nname = "look"\ncommand = ["{python}", "look.py"]\n'))))
    P = build_project(prof, str(tmp_path / "state"), client=object(), foundry=object())
    assert type(P.adapter) is GenericAdapter and not isinstance(P.adapter, SoftwareAdapter)
    assert PK.kind_of(P) == "game" and G.HOOKS_OFF == {} and G.hooks_env(str(root)) == {}
    monkeypatch.setenv("SOME_GAME_SETTING", "1")
    head = git(root, "rev-parse", "HEAD")
    monkeypatch.setattr(procjob, "run_bounded", lambda *a, **k: pytest.fail("a game's check ran elsewhere"))
    [row] = P.adapter.verify(P.adapter.describe("S-1"), "verify", head, head)
    env = json.loads(said(row, "ENV"))
    assert env["SOME_GAME_SETTING"] == "1" and env["FOUNDRY_COORD_TASK"] == "S-1"
    assert os.path.samefile(said(row, "CWD"), root)
    seen = {}
    monkeypatch.setattr(G.Workspace, "_proc", lambda self, args, timeout=None, env=None, input=None:
                        (seen.update(env=env), (0, "", ""))[1])
    P.ws.run("status")
    assert seen["env"] == G.git_env(None, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")


def test_the_example_loads_and_the_shipped_games_are_games():
    here = os.path.join(os.path.dirname(cli.__file__), "projects")
    kinds = {n: PK.kind_of(load(os.path.join(here, n, "project.example.toml")))
             for n in os.listdir(here) if os.path.isfile(os.path.join(here, n, "project.example.toml"))}
    assert kinds.pop("software") == "python"
    assert len(kinds) == 3 and set(kinds.values()) == {"game"}


# ------------------------------------------------------------------ new-project and remove-project

@pytest.fixture()
def who(monkeypatch):
    for k in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(k, "test")
    for k in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(k, "test@example.com")


def new(tmp_path, *more, pid="my-tool", kit="python", repo=None) -> int:
    return cli.main(["new-project", "--id", pid, "--name", "My tool", "--repo", str(repo or tmp_path / pid),
                     "--kit", kit, "--draft-dir", str(tmp_path / "profiles"), *more])


def started(tmp_path, pid="my-tool"):
    """The draft as the owner puts it in place: loaded the way the coordinator loads it."""
    d = tmp_path / "profiles" / pid
    (d / "project.draft.toml").rename(d / "project.toml")
    refused: list = []
    [prof] = cli.load_profiles([str(tmp_path / "profiles")], str(tmp_path / "state"), refused=refused)
    assert not refused
    return prof


def test_a_new_python_project(tmp_path, who, capsys, monkeypatch):
    monkeypatch.setattr(G, "HOOKS_OFF", {})
    assert new(tmp_path) == 0, capsys.readouterr().err
    root = tmp_path / "my-tool"
    assert git(root, "status", "--porcelain") == "" and len(git(root, "log", "--format=%h").splitlines()) == 1
    assert (root / "src" / "my_tool" / "__init__.py").read_text() == '"""My tool"""\n'
    for p in git(root, "ls-files").splitlines():
        text = (root / p).read_bytes()
        assert b"{{" not in text and b"\r" not in text, p
    assert cli.load_profiles([str(tmp_path / "profiles")], str(tmp_path / "state")) == []      # a draft
    prof = started(tmp_path)
    assert PK.kind_of(prof) == "python" and [c.name for c in prof.checks] == ["tests"]
    ad = load_adapter(prof, str(tmp_path / "state"))
    assert isinstance(ad, SoftwareAdapter) and ad.list_tasks() == []

    # a first sprint, with the kit's own check. The setup would download pytest; the test has it
    prof.raw["software"].update(env="none", setup_command=[])
    item = {"id": "S-1", "title": "t", "spec": "x", "scope": ["src/my_tool/a.py", "tests/test_a.py"]}
    base = commit(root, {"foundry/tasks.json": json.dumps([item], indent=1) + "\n"}, "S-1")
    spec = ad.describe("S-1")
    assert ad.preflight_task(spec) is None
    good = commit(root, {"src/my_tool/a.py": "N = 1\n",
                         "tests/test_a.py": "from my_tool.a import N\n\n\ndef test_n():\n    assert N == 1\n"})
    got = {r.check: r for r in ad.verify(spec, "verify", good, base)}
    assert got["tests"].result == "PASS", got["tests"].detail
    bad = commit(root, {"src/my_tool/a.py": "N = 2\n"})
    assert {r.check: r.result for r in ad.verify(spec, "verify", bad, base)}["tests"] == "FAIL"


def test_a_new_blank_project_runs_the_commands_it_was_given(tmp_path, who, capsys, monkeypatch):
    monkeypatch.setattr(G, "HOOKS_OFF", {})
    assert new(tmp_path, kit="blank") == 2 and "--check" in capsys.readouterr().err
    assert not (tmp_path / "my-tool").exists()
    look = '["{python}", "-c", "import os; print(sorted(os.listdir()))"]'
    assert new(tmp_path, "--check", f"look={look}", "--check", "lint=no-such-tool check src",
               "--allow", "package.json", "--client", "kilo", kit="blank") == 0, capsys.readouterr().err
    prof = started(tmp_path)
    assert PK.kind_of(prof) == "blank" and "package.json" in prof.raw["workspace"]["allowed_dirs"]
    assert prof.raw["client"]["kind"] == "kilo"
    assert [c.command for c in prof.checks][1] == ["no-such-tool", "check", "src"]
    root = tmp_path / "my-tool"
    assert not (root / "pytest.ini").exists()
    item = {"id": "S-1", "title": "t", "spec": "x", "scope": ["src/a"]}
    sha = commit(root, {"foundry/tasks.json": json.dumps([item])}, "S-1")
    ad = load_adapter(prof, str(tmp_path / "state"))
    got = {r.check: r for r in ad.verify(ad.describe("S-1"), "verify", sha, sha)}
    assert got["look"].result == "PASS" and "AGENTS.md" in got["look"].detail
    assert got["lint"].result == "UNKNOWN"


@pytest.mark.parametrize("args,says", [
    (["--check", "lint"], "name=command"), (["--check", "a=x && y"], "belongs to a shell"),
    (["--check", "a=run {home}"], "only {task}"), (["--check", 'a=["x"'], "JSON"),
    (["--allow", "../other"], "--allow"), (["--package", "a-b"], "--package"),
    (["--push"], "needs a remote"),
])
def test_what_new_project_refuses_leaves_nothing_behind(tmp_path, who, capsys, args, says):
    assert new(tmp_path, *args) == 2
    assert says in capsys.readouterr().err
    assert not (tmp_path / "profiles").exists() and not (tmp_path / "my-tool" / "src").exists()


def test_new_project_never_writes_into_a_repository_with_work(tmp_path, who, capsys):
    root, head = make_repo(tmp_path, "old", TASKS, FILES)
    assert new(tmp_path, repo=root) == 2 and "already has commits" in capsys.readouterr().err
    assert git(root, "rev-parse", "HEAD") == git(root, "log", "--format=%H", "-1") and not git(
        root, "status", "--porcelain")
    for pid in ("software", "roblox", "../x", "Big"):
        assert new(tmp_path, pid=pid, repo=tmp_path / "r") == 2
    assert new(tmp_path) == 0
    assert new(tmp_path, repo=tmp_path / "second") == 2 and "already exists" in capsys.readouterr().err


def test_new_project_looks_at_and_writes_into_the_coordinator_s_projects(tmp_path, who, capsys):
    root, _ = make_repo(tmp_path, "game", TASKS, {"src/a.txt": "0"})
    path = write_profile(tmp_path, "game", root)
    path.parent.rename(path.parent.with_name("another-folder"))
    args = ["--profiles", str(tmp_path / "profiles"), "new-project", "--kit", "python", "--repo"]
    assert cli.main([*args, str(tmp_path / "x"), "--id", "game"]) == 2
    assert "already exists" in capsys.readouterr().err and not (tmp_path / "x").exists()
    assert cli.main([*args, str(tmp_path / "x"), "--id", "my-tool"]) == 0
    assert (tmp_path / "profiles" / "my-tool" / "project.draft.toml").is_file()


@pytest.mark.parametrize("how", ["the draft", "ctrl-c"])
def test_a_new_project_that_is_stopped_leaves_nothing(tmp_path, who, capsys, monkeypatch, how):
    from foundry_coordinator import newproject as NP
    if how == "the draft":
        (tmp_path / "profiles").write_text("a file where the folder should be")
        assert new(tmp_path) == 2 and "can be run again" in capsys.readouterr().err
        (tmp_path / "profiles").unlink()
    else:
        real = NP.render_one

        def stop(rel, *a):
            if rel == "README.md":
                raise KeyboardInterrupt
            return real(rel, *a)
        monkeypatch.setattr(NP, "render_one", stop)
        with pytest.raises(KeyboardInterrupt):
            new(tmp_path)
        monkeypatch.setattr(NP, "render_one", real)
        assert not (tmp_path / "profiles" / "my-tool").exists()
    assert [p.name for p in (tmp_path / "my-tool").iterdir()] == [".git"]
    assert new(tmp_path) == 0


def test_a_new_project_that_fails_half_way_takes_its_files_back(tmp_path, who, capsys, monkeypatch):
    from foundry_coordinator import newproject as NP
    real = NP._git

    def no_commit(cwd, *args, **kw):
        if args[0] == "commit":
            raise NP.SeedError("git commit: no")
        return real(cwd, *args, **kw)
    monkeypatch.setattr(NP, "_git", no_commit)
    assert new(tmp_path) == 2 and "can be run again" in capsys.readouterr().err
    assert [p.name for p in (tmp_path / "my-tool").iterdir()] == [".git"]
    monkeypatch.setattr(NP, "_git", real)
    assert new(tmp_path) == 0


@pytest.mark.parametrize("gone", [FileNotFoundError, NotADirectoryError])
def test_what_is_not_there_counts_as_taken_back(tmp_path, who, capsys, monkeypatch, gone):
    """A file where the draft's folder should be: Linux says "not a directory", Windows "not found"."""
    from pathlib import Path

    from foundry_coordinator.newgame import _undo_render
    (tmp_path / "profiles").write_text("x")
    real = Path.unlink

    def unlink(self, missing_ok=False):
        if self.name == "project.draft.toml":
            raise gone(str(self))
        return real(self, missing_ok=missing_ok)
    monkeypatch.setattr(Path, "unlink", unlink)
    assert new(tmp_path) == 2 and "can be run again" in capsys.readouterr().err
    assert [p.name for p in (tmp_path / "my-tool").iterdir()] == [".git"]
    for drop in (False, True):
        _undo_render(tmp_path / "profiles", drop_git=drop)                    # a file
        _undo_render(tmp_path / "profiles" / "x", drop_git=drop)              # below a file
        _undo_render(tmp_path / "never", drop_git=drop)


def removal(tmp_path, pid, *more) -> int:
    return cli.main(["--state", str(tmp_path / "state"), "--profiles", str(tmp_path / "profiles"),
                     "remove-project", pid, "--yes", *more])


def known(tmp_path, *profiles):
    """The records of a coordinator that had these projects and is stopped."""
    c = coordinator(tmp_path, list(profiles), {load(str(p)).id: write_ok("src/a.txt") for p in profiles},
                    store_path=tmp_path / "state" / "coordinator.sqlite")
    return c


def test_remove_project_refuses_when_it_cannot_see_the_coordinator(make, tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("FOUNDRY_COORD_STATE", raising=False)
    for k in ("HOME", "USERPROFILE"):                             # not this machine's own coordinator
        monkeypatch.setenv(k, str(tmp_path / "home"))
    e = make()
    args = ["--profiles", str(tmp_path / "profiles"), "remove-project", "tool", "--yes"]

    def refused(state, says) -> None:
        assert cli.main([*(["--state", str(state)] if state else []), *args]) == 2
        assert says in capsys.readouterr().err and e.path.exists()
        assert not (tmp_path / "other" / "removed").exists()
    refused("", "--state")                                        # it would be a guess
    refused(tmp_path / "other", "no coordinator has used")
    # the records of another coordinator, which never had this project
    (tmp_path / "o").mkdir()
    root, _ = make_repo(tmp_path / "o", "game", TASKS, {"src/a.txt": "0"})
    coordinator(tmp_path, [write_profile(tmp_path / "o", "game", root)], {"game": write_ok("src/a.txt")},
                store_path=tmp_path / "other" / "coordinator.sqlite")
    refused(tmp_path / "other", "never had tool")
    c = known(tmp_path, e.path)
    # alive, however old its last sign of life is
    me = c.store.claim_owner()
    c.store.set_meta("owner", json.dumps({"id": me, "beat": time.time() - 5000}))
    refused(tmp_path / "state", "is running")
    c.store.release_owner(me)
    from foundry_coordinator import supervisor as SV
    SV.write_pid_file(str(tmp_path / "state" / SV.PID_FILE))
    refused(tmp_path / "state", "is running")
    os.remove(tmp_path / "state" / SV.PID_FILE)
    assert cli.main(["--state", str(tmp_path / "state"), *args]) == 0, capsys.readouterr().err


def test_remove_project_moves_only_what_is_that_project_s(make, tmp_path, capsys):
    """A game's live settings with a draft of another project in the same folder."""
    e = make()
    root, _ = make_repo(tmp_path, "game", TASKS, {"src/a.txt": "0"})
    game = write_profile(tmp_path, "game", root)
    draft = game.parent / "project.draft.toml"
    draft.write_text(e.path.read_text())
    known(tmp_path, game)
    text = game.read_text()
    e.path.unlink()
    assert removal(tmp_path, "tool") == 0, capsys.readouterr().err
    assert game.read_text() == text and not draft.exists()
    # the same id as a game anywhere: nothing is moved
    draft.write_text(e.ad and text.replace('id = "game"', 'id = "x"'))
    assert removal(tmp_path, "x") == 2 and draft.exists()


def test_remove_project_leaves_the_folder_and_its_history(make, tmp_path, capsys):
    e = make()
    (e.root / "left.txt").write_text("not committed")

    def all_of(root) -> dict:
        return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}
    was, text = all_of(e.root), e.path.read_text()
    envs = tmp_path / "state" / PL.ENVS / "tool" / "x"
    envs.mkdir(parents=True)
    other = tmp_path / "state" / PL.ENVS / "tool2"
    other.mkdir()
    (tmp_path / "state" / "config").mkdir()
    (tmp_path / "state" / "config" / "tool.json").write_text("{}")
    known(tmp_path, e.path)
    assert removal(tmp_path, "tool") == 0, capsys.readouterr().err
    assert all_of(e.root) == was
    assert not e.path.exists() and not envs.parent.exists() and other.exists()
    [kept] = (tmp_path / "state" / "removed").iterdir()
    assert sorted(p.name for p in kept.iterdir()) == ["project.toml", "tool.json"]
    assert (kept / "project.toml").read_text() == text
    assert cli.load_profiles([str(tmp_path / "profiles")], e.state) == []
    assert removal(tmp_path, "tool") == 2


def test_remove_project_refuses(make, tmp_path, capsys, monkeypatch):
    # a game
    root, _ = make_repo(tmp_path, "game", TASKS, {"src/a.txt": "0"})
    game = write_profile(tmp_path, "game", root)
    assert removal(tmp_path, "game") == 2 and "is a game" in capsys.readouterr().err and game.exists()
    # work that is not finished
    e = make()
    c = coordinator(tmp_path, [e.path], {"tool": write_ok("src/a.txt")},
                    store_path=tmp_path / "state" / "coordinator.sqlite")
    c.approve("tool", "S-1", [], "operator")
    assert removal(tmp_path, "tool") == 2 and "S-1" in capsys.readouterr().err and e.path.exists()
    # no OK
    c.store.x("DELETE FROM queue")
    c.store.x("DELETE FROM tasks")
    monkeypatch.setattr("builtins.input", lambda _q: "no")
    assert cli.main(["--state", e.state, "--profiles", str(tmp_path / "profiles"), "remove-project",
                     "tool"]) == 2 and e.path.exists()
    assert removal(tmp_path, "tool") == 0
