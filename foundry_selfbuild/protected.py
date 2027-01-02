"""The guarded files. The list lives here, in code, and is read from the copy that runs.

Five groups. A change to a file of groups 1 to 4 is the owner's to see before a release; group 5
is what every release writes. The list only reports: nothing is enforced.

A pattern is a path, a folder ending in `/**`, or `**/name` for a file name anywhere. Paths
are compared without regard to upper and lower case: the Windows side of the tests does not
tell `Conftest.py` from `conftest.py`. Two folders on the list do not exist yet
(`packaging/gate/`, `foundry_coordinator/projects/foundry/`): they are
named so that they are guarded from their first file on.
"""
from __future__ import annotations

import re

from . import git

# where the version stands, and how its line reads
VERSION_PLACES = (
    ("foundry_router/__init__.py", re.compile(r'^__version__\s*=\s*"(\d+\.\d+\.\d+)"', re.M)),
    ("foundry_coordinator/__init__.py", re.compile(r'^__version__\s*=\s*"(\d+\.\d+\.\d+)"', re.M)),
    ("install/git-server.sh", re.compile(r'^VERSION="(\d+\.\d+\.\d+)"', re.M)),
)

GROUPS = (
    ("tests", "Decides what passes", (
        ".github/**", "pyproject.toml", "requirements*.txt", ".gitattributes",
        "**/conftest.py", "**/pytest.ini", "**/tox.ini", "**/setup.cfg", "setup.py",
        "tests/ci_part.py", "tests/release_key.py", "tests/proc_alive.py",
        "Dockerfile", ".dockerignore", "docker-compose.yml", ".gitmodules",
        "packaging/gate/**", "foundry_selfbuild/**")),
    ("release", "Packages, signs or checks releases", (
        "packaging/**",
        "foundry_client/release_git.py", "foundry_client/release_source.py", "foundry_client/update.py",
        "foundry_router/release_read.py", "foundry_router/release_copy.py",
        "foundry_router/release_source.py", "foundry_router/releases.py",
        "foundry_platform/sshsig.py")),
    ("install", "Installs or limits live parts", (
        "install/**", "contrib/studio-slot/**", "foundry_coordinator/supervisor.py",
        "foundry_client/selfupdate.py", "foundry_client/goback.py", "foundry_client/resources.py",
        # every process of the router and of the coordinator runs these two files first; a
        # change in them beyond the version line is more than a version (see report())
        "foundry_router/__init__.py", "foundry_coordinator/__init__.py")),
    ("answer", "Carries the owner's answer or holds the rules", (
        "foundry_coordinator/control.py", "foundry_coordinator/obligations.py",
        "foundry_coordinator/scope.py", "foundry_coordinator/repair.py",
        "foundry_coordinator/procjob.py", "foundry_coordinator/review.py",
        "foundry_coordinator/profile.py", "foundry_coordinator/adapters/verify_cmd.py",
        "foundry_coordinator/adapters/project.py", "foundry_coordinator/projects/foundry/**",
        "foundry_coordinator/projects/software/**", "foundry_automation/project_kind.py",
        "foundry_automation/role_rules.py", "foundry_automation/schema.py",
        "foundry_automation/owner_agent.py",
        "foundry_router/owner_door.py", "foundry_router/chat_engine.py", "foundry_router/chat_api.py",
        "foundry_router/control_api.py", "foundry_router/control_center.py", "foundry_router/users.py",
        "foundry_router/client_auth.py", "foundry_router/owners.py",
        "foundry_router/automation_api.py", "foundry_router/automation_store.py",
        "foundry_router/owner_settings.py", "foundry_router/secret_store.py",
        "foundry_router/secrets_api.py", "foundry_training/redact.py")),
    ("version", "Version and notes", (
        "foundry_router/__init__.py", "foundry_coordinator/__init__.py", "install/git-server.sh",
        "docs/RELEASE_NOTES.md")),
)
ASKS = ("tests", "release", "install", "answer")      # a change here is the owner's to see
LABEL = {g: label for g, label, _ in GROUPS}


def matches(path: str, pattern: str) -> bool:
    path, pattern = path.replace("\\", "/").casefold(), pattern.casefold()
    if pattern.endswith("/**"):
        return path.startswith(pattern[:-2])
    if pattern.startswith("**/"):
        return path == pattern[3:] or path.endswith("/" + pattern[3:])
    if "*" in pattern:                                  # one star inside a file name, no folder
        head, tail = pattern.split("*", 1)
        return ("/" not in path[len(head):] and path.startswith(head) and path.endswith(tail)
                and len(path) >= len(head) + len(tail))
    return path == pattern


def groups_of(path: str) -> list:
    """Every group a path belongs to, in the list's order ([] = not guarded). A file pytest
    takes its configuration from (guards.is_pytest_config: a test package's `__init__.py`
    too) decides what passes, wherever it lies."""
    from . import guards
    out = [g for g, _, pats in GROUPS if any(matches(path, p) for p in pats)]
    if "tests" not in out and guards.is_pytest_config(path.casefold()):
        out.insert(0, "tests")
    return out


def _only_the_version(repo: str, base: str, head: str, path: str, a: dict, b: dict) -> bool:
    """A version place that is also guarded for another reason (the git server's installer):
    is its version line the only thing that differs (`a`, `b`: the two trees)?"""
    pat = dict(VERSION_PLACES).get(path)
    if a.get(path, "").split(" ")[0] != b.get(path, "").split(" ")[0]:
        return False                               # its file mode differs: that is more than a version
    old, new = git.show(repo, base, path), git.show(repo, head, path)
    if pat is None or old is None or new is None:
        return False
    blank = lambda t: pat.sub("\0the version line\0", t, count=1)          # noqa: E731
    return pat.search(old) is not None and pat.search(new) is not None and blank(old) == blank(new)


def report(repo: str, base: str, head: str) -> dict:
    """Which guarded files differ between two commits, by content (blob id): added, removed
    or changed. {"base", "head", "files": [{path, groups, change, old, new}], "by_group",
    "asks": n} where `asks` counts files of the groups that are the owner's to see."""
    base, head = git.commit(repo, base), git.commit(repo, head)
    a, b = git.tree(repo, base), git.tree(repo, head)
    files = []
    for path in sorted(set(a) | set(b)):
        if a.get(path) == b.get(path):
            continue
        gs = groups_of(path)
        if "version" in gs and len(gs) > 1 and _only_the_version(repo, base, head, path, a, b):
            gs = ["version"]                       # nothing but its version line: the release step's
        if gs:
            files.append({"path": path, "groups": gs,
                          "change": "added" if path not in a else "removed" if path not in b else "changed",
                          "old": a.get(path, ""), "new": b.get(path, "")})
    by = {g: sum(1 for f in files if g in f["groups"]) for g, _, _ in GROUPS}
    return {"base": git.commit(repo, base), "head": git.commit(repo, head), "files": files,
            "by_group": by, "asks": sum(1 for f in files if set(f["groups"]) & set(ASKS)),
            "changed_in_all": sum(1 for p in set(a) | set(b) if a.get(p) != b.get(p))}


def text(rep: dict) -> str:
    if not rep["files"]:
        return f"No guarded file differs ({rep['changed_in_all']} files differ in all)."
    out = [f"{len(rep['files'])} guarded file(s) differ, of {rep['changed_in_all']} in all; "
           f"{rep['asks']} would be the owner's to see:"]
    for g, label, _ in GROUPS:
        rows = [f for f in rep["files"] if g in f["groups"]]
        if rows:
            out.append(f"  {label} ({len(rows)}):")
            out += [f"    {f['change']:8} {f['path']}" for f in rows]
    return "\n".join(out)
