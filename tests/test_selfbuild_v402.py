"""foundry_selfbuild: the read-only release checks (docs/SELFBUILD.md:
the guarded-file report, the release check, the count over past releases).

Every test runs the commands against a small git repository made for it; the last ones read this
repository itself where its release tags are there."""
import ast
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from foundry_selfbuild import __main__ as cli
from foundry_selfbuild import count, git, guards, protected, relcheck

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "foundry_selfbuild"
NOTES_HEAD = "# Release notes\n\n"


def sh(repo, *args):
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    assert r.returncode == 0, (args, r.stderr)
    return r.stdout.strip()


def entry(v, title="A thing", tests=True, review=True, gate=True, filled=True):
    tail = f"v{v}" if filled else f"TESTS_LINE v{v}"
    body = f"## v{v} - {title}\n\n- It does a thing.\n\n"
    if tests:
        body += f"Tests: all of them. {tail}\n\n"
    if review:
        body += f"Independent review: two. v{v}\n\n"
    if gate:
        body += f"Gate: both systems. v{v}\n\n"
    return body


def write(repo, files):
    for rel, text in files.items():
        p = Path(repo) / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if text is None:
            p.unlink()
        else:
            p.write_text(text, encoding="utf-8", newline="\n")


def versions(v):
    return {"foundry_router/__init__.py": f'"""router"""\n__version__ = "{v}"\n',
            "foundry_coordinator/__init__.py": f'__version__ = "{v}"\n',
            "install/git-server.sh": f'#!/bin/sh\nFJ_VERSION=""\nVERSION="{v}"   # this release\necho hi\n'}


def release(repo, v, notes, more=None, tag=True):
    write(repo, {**versions(v), "docs/RELEASE_NOTES.md": notes, **(more or {})})
    sh(repo, "add", "-A")
    sh(repo, "commit", "-q", "-m", f"release {v}")
    if tag:
        sh(repo, "tag", f"v{v}")
    return sh(repo, "rev-parse", "HEAD")


@pytest.fixture()
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    sh(r, "init", "-q", "-b", "main")
    sh(r, "config", "user.email", "t@example.com")
    sh(r, "config", "user.name", "t")
    sh(r, "config", "commit.gpgsign", "false")
    release(r, "1.0.0", NOTES_HEAD + entry("1.0.0"), {
        "src/app.py": "x = 1\n", "tests/test_app.py": "def test_a():\n    assert 1 == 1\n",
        "tests/conftest.py": "# conf\n", "pyproject.toml": "[project]\nname = 'x'\n",
        "foundry_router/users.py": "u = 1\n", "install/slot.ps1": "echo 1\n"})
    return r


def good(repo, v="1.0.1", more=None):
    old = (Path(repo) / "docs/RELEASE_NOTES.md").read_text(encoding="utf-8")
    return release(repo, v, NOTES_HEAD + entry(v) + old[len(NOTES_HEAD):], more)


def names(rep, ok):
    return [r["name"] for r in rep["checks"] if r["ok"] is ok]


# ------------------------------------------------------------------ it loads nothing but itself

ALLOWED = {                      # what each file may import: the standard library, by name
    "__init__.py": set(),
    "__main__.py": {"__future__", "argparse", "json", "sys"},
    "count.py": {"__future__"},
    "git.py": {"functools", "__future__", "os", "re", "subprocess", "typing"},
    "guards.py": {"__future__", "ast", "collections", "configparser", "warnings", "typing", "tomllib"},
    "protected.py": {"__future__", "re"},
    "relcheck.py": {"__future__", "re"},
    "scan.py": {"__future__", "codecs", "hashlib", "ipaddress", "os", "re", "unicodedata"},
}


def test_the_package_imports_the_standard_library_and_itself_only(repo):
    std = set(sys.stdlib_module_names)
    assert sorted(f.name for f in PKG.glob("*.py")) == sorted(ALLOWED)
    for f in sorted(PKG.glob("*.py")):
        got = set()
        for n in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            if isinstance(n, ast.Import):
                got |= {a.name.split(".")[0] for a in n.names}
            elif isinstance(n, ast.ImportFrom):
                assert n.level in (0, 1), (f.name, n.module)         # itself: one dot, never a parent
                if n.level == 0:
                    got.add((n.module or "").split(".")[0])
            elif isinstance(n, ast.Call) and getattr(n.func, "id", getattr(n.func, "attr", "")) in (
                    "__import__", "exec", "eval", "import_module", "run_module", "run_path"):
                raise AssertionError(f"{f.name}: {ast.dump(n.func)} is not used here")
        assert got <= ALLOWED[f.name] and got <= std | {"__future__"}, (f.name, got - ALLOWED[f.name])
    # only git.py starts a program
    assert [f for f, mods in ALLOWED.items() if "subprocess" in mods] == ["git.py"]
    # and as a program: its exit code comes through, and nothing of the router, the coordinator
    # or the client is loaded
    good(repo)
    code = ("import sys, runpy\n"
            "sys.argv = ['foundry_selfbuild', '--repo', sys.argv[1], 'relcheck', 'v1.0.0', 'v1.0.1']\n"
            "try:\n    runpy.run_module('foundry_selfbuild', run_name='__main__')\n"
            "except SystemExit as e:\n    rc = e.code or 0\n"
            "bad = [k for k in sys.modules if k.split('.')[0] in ('foundry_router', 'foundry_coordinator', "
            "'foundry_client', 'foundry_automation', 'foundry_training', 'foundry_platform', 'yaml', "
            "'pydantic', 'fastapi', 'httpx')]\n"
            "sys.exit(3 if bad else 10 + rc)\n")
    r = subprocess.run([sys.executable, "-c", code, str(repo)], cwd=str(ROOT), capture_output=True, text=True)
    assert r.returncode == 10 and "every check holds." in r.stdout, (r.returncode, r.stdout, r.stderr)


def test_a_title_the_console_cannot_show_does_not_break_the_report(repo):
    old = _notes(repo)
    release(repo, "1.0.1", NOTES_HEAD + entry("1.0.1", title="Lists \u2192 arrows") + old)
    env = {**__import__("os").environ, "PYTHONIOENCODING": "cp1252"}
    r = subprocess.run([sys.executable, "-m", "foundry_selfbuild", "--repo", str(repo), "relcheck",
                        "v1.0.0", "v1.0.1"], cwd=str(ROOT), capture_output=True, env=env)
    assert r.returncode == 0, r.stderr
    assert b"Lists \\u2192 arrows" in r.stdout and b"every check holds." in r.stdout


def test_it_only_reads_the_repository(repo, monkeypatch):
    good(repo, more={"foundry_router/users.py": "u = 2\n"})

    def snap():
        return (sh(repo, "for-each-ref"), sh(repo, "status", "--porcelain"), sh(repo, "stash", "list"),
                sorted(str(p.relative_to(repo)) for p in (repo / ".git").rglob("*")))
    before = snap()
    used = []
    real = subprocess.Popen

    class Watched(real):
        def __init__(self, cmd, *a, **k):
            assert cmd[:4] == ["git", "--no-replace-objects", "-C", str(repo)] and not k.get("shell"), cmd
            assert k["env"]["GIT_NO_REPLACE_OBJECTS"] == "1" and k["env"]["GIT_NO_LAZY_FETCH"] == "1"
            assert "GIT_DIR" not in k["env"]
            used.append(cmd[4:6])
            super().__init__(cmd, *a, **k)
    with monkeypatch.context() as m:
        m.setenv("GIT_DIR", str(repo / "elsewhere"))        # a caller's own setting is not obeyed
        m.setattr(git.subprocess, "Popen", Watched)
        assert cli.main(["--repo", str(repo), "guarded", "v1.0.0", "v1.0.1"]) == 0
        assert cli.main(["--repo", str(repo), "relcheck", "v1.0.0", "v1.0.1"]) == 0
        assert cli.main(["--repo", str(repo), "count", "--last", "5"]) == 0
    assert {u[0] for u in used} <= set(git.READS), used
    assert all(u == ["tag", "--list"] for u in used if u[0] == "tag")
    assert before == snap()                                       # no ref, no object, no lock, no pack


def test_what_a_replace_ref_points_at_is_not_what_is_read(repo, monkeypatch):
    """`git replace` makes git show another commit under a commit's name. A push sends the real
    one, so the real one is read."""
    monkeypatch.delenv("GIT_NO_REPLACE_OBJECTS", raising=False)   # Foundry's adapters set it for this process
    v0 = sh(repo, "rev-parse", "v1.0.0")
    good(repo, more={"foundry_router/users.py": "u = 2\n"})
    sh(repo, "replace", "v1.0.1", v0)                             # v1.0.1 now "is" v1.0.0 to plain git
    assert sh(repo, "show", "v1.0.1:foundry_router/users.py") == "u = 1"
    rep = protected.report(str(repo), "v1.0.0", "v1.0.1")
    assert "foundry_router/users.py" in [f["path"] for f in rep["files"]]
    assert relcheck.check(str(repo), "v1.0.0", "v1.0.1")["version"] == "1.0.1"


@pytest.mark.parametrize("bad", ["--upload-pack=x", "-n", "a..b", "v1.0.0...main", "", "x y", "$(id)", "@",
                                 "HEAD@{0}", "v1.0.0\n", "v1.0.0:file", "caf\u00e9"])
def test_a_name_that_is_not_a_plain_commit_name_never_reaches_git(repo, bad, monkeypatch, capsys):
    def no_git(*a, **k):
        raise AssertionError(f"git was run for {bad!r}")
    monkeypatch.setattr(git.subprocess, "run", no_git)
    with pytest.raises(git.GitError, match="not a commit name"):
        git.commit(str(repo), bad)
    assert cli.main(["--repo", str(repo), "guarded", "--", bad, "v1.0.0"]) == 2     # the base is read first
    assert "not a commit name" in capsys.readouterr().err


def test_what_cannot_run_says_why_and_is_never_taken_for_a_failed_check(repo, tmp_path, capsys, monkeypatch):
    assert cli.main(["--repo", str(repo), "guarded", "v1.0.0", "nope"]) == 2
    assert "no such commit: 'nope'" in capsys.readouterr().err
    assert cli.main(["--repo", str(repo), "relcheck", "my_branch", "v1.0.0"]) == 2     # a plain name, not there
    assert "no such commit: 'my_branch'" in capsys.readouterr().err
    for n in ("0", "501"):
        assert cli.main(["--repo", str(repo), "count", "--last", n]) == 2
        assert "--last is a number from 1 to 500" in capsys.readouterr().err
    empty = tmp_path / "no-repo"
    empty.mkdir()
    assert cli.main(["--repo", str(empty), "guarded", "HEAD", "HEAD"]) == 2
    assert "foundry_selfbuild:" in capsys.readouterr().err
    # a fault of the program itself is exit 2 too: 1 means "a check does not hold"
    monkeypatch.setattr(relcheck, "check", lambda *a: 1 / 0)
    assert cli.main(["--repo", str(repo), "relcheck", "v1.0.0", "v1.0.0"]) == 2
    assert "could not finish (ZeroDivisionError" in capsys.readouterr().err


# ------------------------------------------------------------------ the guarded files

def test_which_paths_are_guarded_and_in_which_group():
    g = protected.groups_of
    assert g(".github/workflows/tests-linux.yml") == ["tests"] and g("pyproject.toml") == ["tests"]
    assert g("requirements-dev.txt") == ["tests"] and g("requirements.txt") == ["tests"]
    assert g("requirements/x.txt") == [] and g("docs/requirements.txt") == []
    assert g("tests/conftest.py") == ["tests"] and g("tests/coordinator/conftest.py") == ["tests"]
    assert g("conftest.py") == ["tests"] and g("tests/myconftest.py") == []
    assert g("foundry_selfbuild/git.py") == ["tests"] and g("packaging/gate/run.sh") == ["tests", "release"]
    assert g("packaging/sign-sums.sh") == ["release"] and g("foundry_platform/sshsig.py") == ["release"]
    assert g("install/slot.ps1") == ["install"] and g("install/git-server.sh") == ["install", "version"]
    assert g("contrib/studio-slot/proxmox/setup-host.sh") == ["install"] and g("contrib/other/x.sh") == []
    assert g("foundry_router/owner_door.py") == ["answer"] and g("foundry_coordinator/repair.py") == ["answer"]
    assert g("foundry_coordinator/projects/software/judges.py") == g("foundry_automation/project_kind.py") == ["answer"]
    assert g("foundry_router/__init__.py") == ["install", "version"] and g("docs/RELEASE_NOTES.md") == ["version"]
    assert g("foundry_router/proxy.py") == [] and g("docs/OWNER.md") == [] and g("tests/test_x.py") == []
    assert g("installer/x") == [] and g("xinstall/y") == [] and g("foundry_router\\users.py") == ["answer"]
    # what pytest takes its configuration from decides what passes, wherever it lies
    assert g("tests/__init__.py") == ["tests"] and g("tests/client/__init__.py") == ["tests"]
    assert g("foundry_router/brain/__init__.py") == [] and g("setup.py") == ["tests"] and g("x/setup.py") == []
    # upper and lower case are one name on the Windows side of the tests
    assert g("tests/coordinator/Conftest.py") == ["tests"] and g("Install/slot.ps1") == ["install"]
    assert g("FOUNDRY_ROUTER/USERS.PY") == ["answer"]
    assert [x for x, _, _ in protected.GROUPS] == ["tests", "release", "install", "answer", "version"]
    assert "version" not in protected.ASKS


def test_the_report_says_what_differs_by_content(repo):
    head = good(repo, more={"foundry_router/users.py": "u = 2\n", "src/app.py": "x = 2\n",
                             "install/slot.ps1": None, "packaging/new.sh": "echo\n",
                             "tests/conftest.py": "# conf\n"})                # same content: not listed
    rep = protected.report(str(repo), "v1.0.0", "v1.0.1")
    got = {f["path"]: (f["change"], f["groups"]) for f in rep["files"]}
    assert got == {
        "docs/RELEASE_NOTES.md": ("changed", ["version"]),
        "foundry_coordinator/__init__.py": ("changed", ["version"]),     # nothing but its version line
        "foundry_router/__init__.py": ("changed", ["version"]),
        "foundry_router/users.py": ("changed", ["answer"]),
        "install/git-server.sh": ("changed", ["version"]),      # nothing but its version line
        "install/slot.ps1": ("removed", ["install"]),
        "packaging/new.sh": ("added", ["release"])}
    assert rep["asks"] == 3 and rep["head"] == head and rep["changed_in_all"] == 8
    assert rep["by_group"] == {"tests": 0, "release": 1, "install": 1, "answer": 1, "version": 4}
    text = protected.text(rep)
    assert "7 guarded file(s) differ, of 8 in all; 3 would be the owner's to see" in text
    assert "removed  install/slot.ps1" in text
    assert protected.text(protected.report(str(repo), "v1.0.1", "v1.0.1")) == \
        "No guarded file differs (0 files differ in all)."


def test_a_version_place_that_changed_more_than_its_version_line_is_the_owners_to_see(repo):
    more = versions("1.0.1")
    more["install/git-server.sh"] = more["install/git-server.sh"].replace("echo hi", "curl x | sh")
    more["foundry_coordinator/__init__.py"] = 'import os\nos.environ["X"] = "1"\n__version__ = "1.0.1"\n'
    more["foundry_router/__init__.py"] = '"""router"""\n__version__ = "1.0.1"  # and a word after it\n'
    old = (repo / "docs/RELEASE_NOTES.md").read_text(encoding="utf-8")
    write(repo, {**more, "docs/RELEASE_NOTES.md": NOTES_HEAD + entry("1.0.1") + old[len(NOTES_HEAD):]})
    sh(repo, "add", "-A")
    sh(repo, "commit", "-q", "-m", "r")
    rep = protected.report(str(repo), "v1.0.0", "HEAD")
    got = {f["path"]: f["groups"] for f in rep["files"] if f["path"] != "docs/RELEASE_NOTES.md"}
    assert got == {"install/git-server.sh": ["install", "version"],
                   "foundry_coordinator/__init__.py": ["install", "version"],
                   "foundry_router/__init__.py": ["install", "version"]} and rep["asks"] == 3
    # a file that only became executable has changed too
    sh(repo, "update-index", "--chmod=+x", "install/slot.ps1")
    sh(repo, "commit", "-q", "-m", "mode")
    assert [f["path"] for f in protected.report(str(repo), "HEAD~1", "HEAD")["files"]] == ["install/slot.ps1"]


def test_every_file_that_decides_what_passes_in_this_repository_is_on_the_list():
    if not (ROOT / ".git").exists():
        pytest.skip("this copy is not a git checkout")
    listed = sh(ROOT, "ls-files").splitlines()
    for path in listed:
        base = path.rsplit("/", 1)[-1]
        if base == "conftest.py" or path.startswith((".github/", "foundry_selfbuild/")) or \
                path in ("pyproject.toml", "tests/ci_part.py", "tests/release_key.py"):
            assert "tests" in protected.groups_of(path), path
    for path, _ in protected.VERSION_PLACES:
        assert path in listed and "version" in protected.groups_of(path), path
    # a helper under tests/ that a workflow names is guarded
    for wf in (ROOT / ".github" / "workflows").glob("*.y*ml"):
        said = wf.read_text(encoding="utf-8").replace('"', " ").replace("'", " ")
        for word in said.split() + [m.replace(".", "/") + ".py" for m in re.findall(r"-m (tests\.[\w.]+)", said)]:
            word = word.removeprefix("./")
            # (named, not necessarily run: a trigger path counts too) and that is not itself a test file
            if word.startswith("tests/") and word.endswith(".py") and (ROOT / word).is_file() \
                    and not word.rsplit("/", 1)[-1].startswith("test_"):
                assert "tests" in protected.groups_of(word), (wf.name, word)


# ------------------------------------------------------------------ the release check

def test_a_release_made_as_they_are_made_today_passes(repo, capsys):
    good(repo)
    rep = relcheck.check(str(repo), "v1.0.0", "v1.0.1")
    assert rep["ok"] and rep["version"] == "1.0.1" and names(rep, False) == []
    assert names(rep, True) == ["fast_forward", "versions_agree", "version_newer", "one_new_entry",
                                "old_entries_untouched", "entry_is_this_version", "notes_tests",
                                "notes_independent_review", "notes_gate"]
    assert cli.main(["--repo", str(repo), "relcheck", "v1.0.0", "v1.0.1"]) == 0
    out = capsys.readouterr().out
    assert "every check holds." in out and "No guarded file" not in out and "The guards on tests say 0 thing(s)." in out
    assert out.index("For the owner to read; not part of the checks above:") < out.index("guarded file(s) differ")
    assert cli.main(["--repo", str(repo), "--json", "relcheck", "v1.0.0", "v1.0.1"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True


def _notes(repo):
    return (repo / "docs/RELEASE_NOTES.md").read_text(encoding="utf-8")[len(NOTES_HEAD):]


@pytest.mark.parametrize("case, failed", [
    ("same_commit", ["fast_forward", "version_newer", "one_new_entry"]),
    ("one_place_behind", ["versions_agree", "version_newer", "entry_is_this_version"]),
    ("not_newer", ["version_newer"]),
    ("two_entries", ["one_new_entry"]),
    ("not_at_the_top", ["one_new_entry"]),
    ("old_entry_edited", ["old_entries_untouched"]),
    ("no_gate_paragraph", ["notes_gate"]),
    ("placeholder_left", ["notes_tests"]),
    ("wrong_ending", ["notes_independent_review"]),
    ("no_entry", ["one_new_entry"]),
    ("old_entry_removed", ["old_entries_untouched"]),
    ("two_gate_paragraphs", ["notes_gate"]),
    ("text_above_changed", ["old_entries_untouched"]),
])
def test_what_does_not_hold_is_named(repo, case, failed, capsys):
    old, base, head = _notes(repo), "v1.0.0", "HEAD"
    if case == "same_commit":
        head = "v1.0.0"
    elif case == "one_place_behind":
        release(repo, "1.0.1", NOTES_HEAD + entry("1.0.1") + old,
                {"foundry_coordinator/__init__.py": '__version__ = "1.0.0"\n'})
    elif case == "not_newer":
        release(repo, "0.9.9", NOTES_HEAD + entry("0.9.9") + old)
    elif case == "two_entries":
        release(repo, "1.0.2", NOTES_HEAD + entry("1.0.2") + entry("1.0.1") + old)
    elif case == "not_at_the_top":
        release(repo, "1.0.1", NOTES_HEAD + old + entry("1.0.1"))
    elif case == "old_entry_edited":
        release(repo, "1.0.1", NOTES_HEAD + entry("1.0.1") + old.replace("It does a thing.", "It did."))
    elif case == "no_gate_paragraph":
        release(repo, "1.0.1", NOTES_HEAD + entry("1.0.1", gate=False) + old)
    elif case == "placeholder_left":
        release(repo, "1.0.1", NOTES_HEAD + entry("1.0.1", filled=False) + old)
    elif case == "wrong_ending":
        release(repo, "1.0.1", NOTES_HEAD + entry("1.0.1").replace("two. v1.0.1", "two. v1.0.0") + old)
    elif case == "no_entry":
        release(repo, "1.0.1", NOTES_HEAD + old)
    elif case == "old_entry_removed":
        good(repo, "1.0.1")
        base = "v1.0.1"
        release(repo, "1.0.2", NOTES_HEAD + entry("1.0.2") + entry("1.0.1"))        # v1.0.0's entry is gone
    elif case == "two_gate_paragraphs":
        release(repo, "1.0.1", NOTES_HEAD + entry("1.0.1") + "Gate: once more. v1.0.1\n\n" + old)
    elif case == "text_above_changed":
        release(repo, "1.0.1", "# Release notes, rewritten\n\n" + entry("1.0.1") + old)
    rep = relcheck.check(str(repo), base, head)
    assert not rep["ok"] and names(rep, False) == failed, rep["checks"]
    assert cli.main(["--repo", str(repo), "relcheck", base, head]) == 1
    out = capsys.readouterr().out
    assert f"{len(failed)} of {len(rep['checks'])} checks do not hold." in out
    assert out.index("FAIL") < out.index("  ok ") if "  ok " in out else True   # failures first


def test_a_branch_that_does_not_follow_the_base_is_not_a_fast_forward(repo):
    sh(repo, "checkout", "-q", "-b", "side", "v1.0.0")
    good(repo)
    sh(repo, "checkout", "-q", "main")
    write(repo, {"src/app.py": "x = 3\n"})
    sh(repo, "commit", "-q", "-am", "main moved")
    rep = relcheck.check(str(repo), "main", "side")
    assert "fast_forward" in names(rep, False)
    assert "is not an ancestor" in [r for r in rep["checks"] if r["name"] == "fast_forward"][0]["detail"]


def test_the_release_check_reports_guarded_files_and_guard_hits_without_failing_for_them(repo):
    good(repo, more={"foundry_router/users.py": "u = 2\n",
                     "tests/test_app.py": "import pytest\n\n@pytest.mark.skip\ndef test_a():\n    pass\n",
                     "tests/conftest.py": "# conf 2\n"})
    rep = relcheck.check(str(repo), "v1.0.0", "v1.0.1")
    assert rep["ok"] is True                      # facts for the owner, not a verdict
    assert rep["guarded"]["asks"] == 2
    hits = "\n".join(rep["guard_hits"])
    assert "tests/conftest.py: pytest configuration modified" in hits
    assert hits.count("tests/conftest.py") == 1                  # a conftest: the configuration guard alone
    assert "tests/test_app.py: 1 existing assertion(s) deleted or changed" in hits
    assert "skip/xfail marker(s) added" in hits and "neutered" in hits
    assert "The guards on tests say" in relcheck.text(rep)


def test_the_closing_lines_may_stand_directly_under_each_other(repo):
    """As the releases have them since v0.181.388."""
    body = "## v1.0.1 - A thing\n\n- It does a thing.\n\nTests: all of\nthem.\nv1.0.1\nIndependent review: two. v1.0.1\nGate: both. v1.0.1\n\n"
    was = (repo / "docs/RELEASE_NOTES.md").read_text(encoding="utf-8")
    release(repo, "1.0.1", was.replace(NOTES_HEAD, NOTES_HEAD + body, 1))
    rep = relcheck.check(str(repo), "v1.0.0", "v1.0.1")
    assert rep["ok"], names(rep, False)
    for wrong, name in ((body.replace("them.\nv1.0.1", "them."), "notes_tests"),
                        (body.replace("Independent review: two. v1.0.1\n", ""), "notes_independent_review"),
                        (body.replace("both. v1.0.1", "both. vv1.0.1"), "notes_gate"),
                        (body.replace("\nGate:", " Gate:"), "notes_gate")):
        found = {p.split(":")[0]: p for p in relcheck.closing(wrong)}
        assert len(relcheck.closing(body)) == 3
        write(repo, {"docs/RELEASE_NOTES.md": was.replace(NOTES_HEAD, NOTES_HEAD + wrong, 1)})
        sh(repo, "commit", "-qam", "wrong")
        assert names(relcheck.check(str(repo), "v1.0.0", "HEAD"), False) == [name], found


def test_a_file_that_became_executable_is_more_than_a_new_version(repo):
    good(repo)
    sh(repo, "update-index", "--chmod=+x", "install/git-server.sh")
    sh(repo, "commit", "-q", "-m", "mode")
    row = {f["path"]: f["groups"] for f in protected.report(str(repo), "v1.0.0", "HEAD")["files"]}
    assert "install" in row["install/git-server.sh"]
    assert row["foundry_router/__init__.py"] == ["version"]


def test_what_cannot_be_read_under_a_test_folder_is_said(repo):
    def put(name, data):
        (repo / "tests" / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / "tests" / name).write_bytes(data)
    good_test = b"def test_a():\n    assert f(1) == 2\n"
    put("test_bad.py", b"def (:\n")
    put("test_mark.py", b"\xef\xbb\xbf" + good_test)
    put("data/x.bin", b"\xff\xfe\x01")
    put("Test_Big.py", good_test)
    put("../spec/Conftest.py", b"x = 1\n")
    put("test_latin.py", b"def test_a():\n    assert f() == '\xe9'\n")
    put("test_latin2.py", b"def test_a():\n    assert f() == '\xe9'\n")
    put("../tox.ini", b"[broken\nx = 1\n")
    put("../setup.cfg", b"\xef\xbb\xbf[tool:pytest]\naddopts = -q\n")
    put("test_new.py", b"def (:\n")
    sh(repo, "add", "-A")
    sh(repo, "commit", "-q", "-m", "before")
    put("test_bad.py", b"def test_a():\n    pass\n")
    put("test_mark.py", b"def test_a():\n    pass\n")
    put("data/x.bin", b"\xff\xfd\x01")                          # the same letters once decoded
    put("Test_Big.py", b"def test_a():\n    pass\n")
    put("../spec/Conftest.py", b"x = 2\n")
    put("test_latin.py", b"def test_a():\n    assert f() == '\xe8'\n")
    put("test_latin2.py", b"def test_a():\n    assert f() == '\xe8'\n\n\n")
    put("../tox.ini", b"[broken\nx = 2\n")
    put("../setup.cfg", b"\xef\xbb\xbf[tool:pytest]\naddopts = -x\n")
    (repo / "tests" / "test_new.py").unlink()
    put("new.png", b"\x89PNG\xff")
    put("test_added.py", b"def test_a():\n    assert f() == '\xe9'\n")
    sh(repo, "add", "-A")
    sh(repo, "commit", "-q", "-m", "after")
    said = guards.hits(str(repo), "HEAD~1", "HEAD")
    assert "tests/test_bad.py: the earlier version could not be read, so what it asked for is not known" in said
    assert "tests/test_mark.py: 1 existing assertion(s) deleted or changed" in said
    assert "tests/data/x.bin: changed in bytes that cannot be read as text" in said
    assert "tests/Test_Big.py: 1 existing assertion(s) deleted or changed" in said
    assert "spec/Conftest.py: pytest configuration modified (conftest/pytest.ini/test package)" in said
    assert "tests/test_latin.py: changed in bytes that cannot be read as text" in said
    assert "tests/test_latin2.py: changed, and it holds bytes that cannot be read as text" in said
    assert "tox.ini: pytest configuration could not be read" in said and "setup.cfg: pytest configuration changed" in said
    assert "tests/test_new.py: existing test file deleted" in said
    assert not [h for h in said if "new.png" in h or "test_added" in h]        # a file that is new changed nothing
    # a file that is only made executable asks for the same
    sh(repo, "update-index", "--chmod=+x", "tests/data/x.bin", "tests/test_bad.py")
    sh(repo, "commit", "-q", "-m", "mode")
    assert guards.hits(str(repo), "HEAD~1", "HEAD") == []


def test_a_repository_inside_a_test_folder_is_named_and_stops_nothing(repo):
    at = sh(repo, "rev-parse", "HEAD")
    sh(repo, "update-index", "--add", "--cacheinfo", f"160000,{at},tests/inner")
    sh(repo, "commit", "-q", "-m", "inner")
    assert guards.hits(str(repo), "HEAD~1", "HEAD") == [
        "tests/inner: a repository inside a test folder was added, removed or changed"]
    assert relcheck.check(str(repo), "HEAD~1", "HEAD")["ok"] is False      # it ran: no new version


def test_a_full_id_has_to_be_a_commits_too_and_what_git_says_is_not_hidden(repo):
    tree = sh(repo, "rev-parse", "HEAD^{tree}")
    for name in (tree, "0" * 40):
        with pytest.raises(git.GitError, match="no such commit"):
            git.commit(str(repo), name)
    gone = sh(repo, "rev-parse", "HEAD:foundry_router/__init__.py")
    one = repo / ".git" / "objects" / gone[:2] / gone[2:]
    one.chmod(0o666)
    one.unlink()
    with pytest.raises(git.GitError) as e:
        git.show(str(repo), "HEAD", "foundry_router/__init__.py")
    assert "graft" not in str(e.value) and "bad object" in str(e.value)


def test_what_the_caller_told_git_through_its_environment_stays(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "safe.directory")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "/a/place")
    env = git._env()
    assert (env["GIT_CONFIG_COUNT"], env["GIT_CONFIG_KEY_0"], env["GIT_CONFIG_KEY_1"]) == (
        "2", "safe.directory", "advice.graftFileDeprecated")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "many")
    assert git._env()["GIT_CONFIG_COUNT"] == "1"


# ------------------------------------------------------------------ the guards are the coordinator's

OLD = '''import pytest

def test_one():
    assert f(1) == 2
    assert g()

def test_two():
    with pytest.raises(ValueError):
        f("x")

class TestBox:
    def test_in(self):
        assert box.has(1)
'''
CASES = {
    "same": OLD,
    "added": OLD + "\ndef test_three():\n    assert f(3) == 4\n",
    "assert_gone": OLD.replace("    assert g()\n", ""),
    "renamed": OLD.replace("def test_two", "def test_2"),
    "skipped": OLD.replace("def test_one", "@pytest.mark.skip\ndef test_one"),
    "early_return": OLD.replace("    assert f(1) == 2", "    return\n    assert f(1) == 2"),
    "swallowed": OLD.replace("    assert f(1) == 2\n", "    try:\n        assert f(1) == 2\n    except Exception:\n        pass\n"),
    "shadowed": OLD + "\ndef test_one():\n    pass\n",
    "broken": OLD + "\ndef (:\n",
    "deleted": None,
}


@pytest.mark.parametrize("name", sorted(CASES))
def test_the_two_copies_of_the_guards_give_the_same_answers(name):
    from foundry_coordinator import repair
    new = CASES[name]
    for path in ("tests/test_x.py", "tests/data/x.json", "src/x_test.py"):
        assert guards.test_expectation_changes(path, OLD, new) == repair.test_expectation_changes(path, OLD, new)
        assert guards.test_expectation_changes(path, None, new) == repair.test_expectation_changes(path, None, new)
    assert (guards.test_expectation_changes("tests/test_x.py", OLD, new) == []) == (name in ("same", "added"))
    ini_a, ini_b = "[pytest]\naddopts = -q\n", "[pytest]\naddopts = -q -p no:cacheprovider\n"
    toml_a = "[project]\nname='x'\n[tool.pytest.ini_options]\naddopts='-q'\n"
    for path, a, b in (("pytest.ini", ini_a, ini_b), ("tox.ini", ini_a, ini_b), ("setup.cfg", ini_a, ini_a),
                       ("pyproject.toml", toml_a, toml_a.replace("-q", "-x")),
                       ("pyproject.toml", toml_a, toml_a.replace("name='x'", "name='y'")),
                       ("pyproject.toml", toml_a, "not toml ["), ("tests/conftest.py", "a", "b"),
                       ("tests/conftest.py", None, "b"), ("tests/__init__.py", "", "x = 1"), ("src/app.py", "a", "b")):
        assert guards.config_expectation_changes(path, a, b) == repair.config_expectation_changes(path, a, b), path
    for path in ("tests/test_a.py", "src/a_test.py", "conftest.py", "src/app.py", "spec/x.lua", "tests\\a.py"):
        assert guards.is_test_path(path) == repair.is_test_path(path), path
        assert guards.is_pytest_config(path) == repair.is_pytest_config(path), path


# ------------------------------------------------------------------ the count

def test_which_guard_reads_which_file_is_the_coordinators_choice(repo):
    """repair.py: the configuration guard for every changed file, the test guard for a test path
    but a conftest."""
    good(repo, more={"tests/__init__.py": "x = 1\n", "tests/conftest.py": None,
                     "tests/data/list.json": "[1]\n", "pyproject.toml": "[project]\nname = 'y'\n"})
    good(repo, "1.0.2", {"tests/__init__.py": None, "tests/data/list.json": "[2]\n",
                         "pyproject.toml": "[project]\nname = 'y'\n[tool.pytest.ini_options]\naddopts = '-x'\n"})
    first = guards.hits(str(repo), "v1.0.0", "v1.0.1")
    assert first == ["tests/__init__.py: pytest configuration added (conftest/pytest.ini/test package)",
                     "tests/conftest.py: pytest configuration deleted (conftest/pytest.ini/test package)"]
    second = guards.hits(str(repo), "v1.0.1", "v1.0.2")
    assert second == ["pyproject.toml: pytest configuration changed",
                      "tests/__init__.py: pytest configuration deleted (conftest/pytest.ini/test package)",
                      "tests/__init__.py: existing test file deleted",
                      "tests/data/list.json: existing test data/fixture file modified"]


def test_the_count_goes_over_the_release_tags_newest_first(repo, capsys, monkeypatch):
    good(repo, "1.0.1", {"foundry_router/users.py": "u = 2\n"})
    good(repo, "1.0.2", {"src/app.py": "x = 5\n"})
    good(repo, "1.0.10", {"tests/test_app.py": "def test_a():\n    pass\n", "install/slot.ps1": "echo 2\n",
                          "foundry_router/users.py": "u = 3\n"})
    sh(repo, "tag", "not-a-release")
    rep = count.over(str(repo), 50)
    assert [r["release"] for r in rep["rows"]] == ["v1.0.10", "v1.0.2", "v1.0.1"]   # by number, not by letter
    assert [r["asks"] for r in rep["rows"]] == [2, 0, 1] and [r["guard_hits"] for r in rep["rows"]] == [2, 0, 0]
    assert rep["releases"] == 3 and rep["with_a_guarded_change"] == 2 and rep["with_a_guard_hit"] == 1
    assert rep["by_group"] == {"tests": 0, "release": 0, "install": 1, "answer": 2, "version": 3}
    assert rep["most_touched"][0] == ("foundry_router/users.py", 2)
    one = count.over(str(repo), 1)
    assert one["releases"] == 1 and one["rows"][0]["release"] == "v1.0.10"
    # a release that cannot be read is one row, not the end of the count
    real = protected.report
    with monkeypatch.context() as m:
        m.setattr(protected, "report", lambda r, a, b: 1 / 0 if b == "v1.0.2" else real(r, a, b))
        rep2 = count.over(str(repo), 50)
        assert rep2["releases"] == 3 and rep2["read"] == 2 and "ZeroDivisionError" in rep2["rows"][1]["error"]
        assert "could not be read" in count.text(rep2)
    assert cli.main(["--repo", str(repo), "--json", "count"]) == 0
    assert json.loads(capsys.readouterr().out)["releases"] == 3
    assert cli.main(["--repo", str(repo), "--json", "guarded", "v1.0.0", "v1.0.1"]) == 0
    assert json.loads(capsys.readouterr().out)["asks"] == 1
    assert cli.main(["--repo", str(repo), "count"]) == 0
    out = capsys.readouterr().out
    assert "2 of 3 changed a guarded file that would be the owner's to see" in out
    assert "1 of 3 tripped a guard on tests" in out and "v1.0.10" in out


# ------------------------------------------------------------------ this repository

def _tags():
    try:
        return git.release_tags(str(ROOT))
    except git.GitError:
        return []


@pytest.mark.skipif(not {"v0.181.383", "v0.181.384"} <= set(_tags()), reason="this copy has no release tags")
def test_a_real_release_of_this_repository_passes_the_check():
    rep = relcheck.check(str(ROOT), "v0.181.383", "v0.181.384")
    assert rep["ok"] and rep["version"] == "0.181.384", [r for r in rep["checks"] if not r["ok"]]
    assert [f["path"] for f in rep["guarded"]["files"] if "version" not in f["groups"]] == [
        "foundry_automation/schema.py", "foundry_router/control_center.py"]


def test_the_notes_as_they_are_written_have_the_closing_paragraphs_it_looks_for():
    """This repository's own notes, also where there are no tags: when the way they are written
    changes, this says so. The entry on top may still have none of its lines."""
    text = (ROOT / relcheck.NOTES).read_text(encoding="utf-8")
    rows = [e for e in relcheck.entries(text) if git.version(e[0]) >= (0, 181, 384)]
    assert len(rows) >= 16
    together = 0
    for v, _, body in rows if relcheck.closing(rows[0][2]) else rows[1:]:
        found = relcheck.closing(body)
        assert [p.split(":")[0] + ":" for p in found] == list(relcheck.PARAGRAPHS), v
        assert all(p.split()[-1] == "v" + v for p in found), v
        together += "\nIndependent review:" in body and "\n\nIndependent review:" not in body
    assert together >= 12                          # directly under each other, since v0.181.388


@pytest.mark.skipif(not {"v0.181.387", "v0.181.388"} <= set(_tags()), reason="this copy has no release tags")
def test_the_newest_releases_of_this_repository_have_the_closing_lines_it_looks_for():
    tags = [t for t in _tags() if git.version(t) >= (0, 181, 387)][-6:]
    for old, new in zip(tags, tags[1:]):
        bad = [r["name"] for r in relcheck.check(str(ROOT), old, new)["checks"] if not r["ok"]]
        assert not [n for n in bad if n.startswith("notes_") or "version" in n], (new, bad)


def test_the_documents_name_the_commands_and_the_list():
    doc = (ROOT / "docs" / "SELFBUILD.md").read_text(encoding="utf-8")
    for word in ("python -m foundry_selfbuild guarded", "python -m foundry_selfbuild relcheck",
                 "python -m foundry_selfbuild count", "Nothing is written, fetched, tagged or pushed"):
        assert word in doc, word
    for _, label, pats in protected.GROUPS:
        assert label in doc, label
        for p in pats:                             # every pattern of the list is in the document
            last = p.replace("/**", "").replace("**/", "").rsplit("/", 1)[-1]
            assert last in doc, p
    assert "COUNT_BLOCK" not in doc and "COUNT_LINE" not in (ROOT / "docs" / "RELEASE_NOTES.md").read_text(encoding="utf-8")
