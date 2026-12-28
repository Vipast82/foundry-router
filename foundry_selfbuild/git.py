"""The few git reads the checks need. Read-only commands only, and never through a shell.

Every call goes through `_git`: git is told to read the real objects (no `replace` refs, no
grafts: what a push would send), to fetch nothing that is missing (a partial clone), and to
use the repository it is pointed at, whatever the caller's own git environment says.
"""
from __future__ import annotations

import functools
import os
import re
import subprocess
from typing import Optional

REF = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._/~^-]{0,199}\Z")
SHA = re.compile(r"[0-9a-f]{40}\Z")
TAG = re.compile(r"v(\d+)\.(\d+)\.(\d+)\Z")
READS = ("rev-parse", "ls-tree", "show", "merge-base", "tag")        # the only commands used
_DROPPED = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
            "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE")
_NOT_THERE = ("does not exist in", "exists on disk, but not in")


class GitError(RuntimeError):
    pass


def _env() -> dict:
    env = {k: v for k, v in os.environ.items() if k not in _DROPPED}
    env.update(GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0",
               GIT_GRAFT_FILE=os.devnull)
    # without this git talks about that file first, before what went wrong; added after what the
    # caller set this way (a safe.directory, say)
    n = env.get("GIT_CONFIG_COUNT", "")
    n = int(n) if n.isdigit() else 0
    env.update({"GIT_CONFIG_COUNT": str(n + 1), f"GIT_CONFIG_KEY_{n}": "advice.graftFileDeprecated",
                f"GIT_CONFIG_VALUE_{n}": "false"})
    return env


def _git(repo: str, *args: str):
    assert args and args[0] in READS, args[:1]
    try:
        return subprocess.run(["git", "--no-replace-objects", "-C", repo, *args], capture_output=True,
                              timeout=120, env=_env(), stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise GitError(f"git {args[0]}: {type(e).__name__}") from e


def run(repo: str, *args: str) -> str:
    r = _git(repo, *args)
    if r.returncode != 0:
        raise GitError(f"git {args[0]}: {r.stderr.decode('utf-8', 'replace').strip()[:300] or 'failed'}")
    return r.stdout.decode("utf-8", "replace")


def ref(name: str) -> str:
    """A commit name as the caller gave it, or an error: never an option, never a range."""
    if not REF.match(name or "") or ".." in name or name.startswith("-"):
        raise GitError(f"not a commit name: {name!r}")
    return name


def commit(repo: str, name: str) -> str:
    """The full id of a commit. A full id is asked for too (it may be a tree's), once."""
    return _full_id(repo, name) if SHA.match(name or "") else _commit(repo, name)


@functools.lru_cache(maxsize=4096)
def _full_id(repo: str, sha: str) -> str:
    return _commit(repo, sha)


def _commit(repo: str, name: str) -> str:
    r = _git(repo, "rev-parse", "--verify", "--quiet", ref(name) + "^{commit}")
    out = r.stdout.decode("utf-8", "replace").strip()
    if r.returncode != 0 or not SHA.match(out):
        why = r.stderr.decode("utf-8", "replace").strip()[:200]
        raise GitError(f"no such commit: {name!r}" + (f" ({why})" if why else ""))
    return out


def tree(repo: str, at: str) -> dict:
    """{path: "mode id"} of every entry at a commit: files, links and submodules. The mode
    is part of it: a file that becomes executable, or a link, has changed."""
    out = {}
    for row in run(repo, "ls-tree", "-r", "-z", commit(repo, at)).split("\0"):
        if "\t" in row:
            meta, path = row.split("\t", 1)
            mode, _kind, obj = meta.split()[:3]
            out[path] = f"{mode} {obj}"
    return out


def show(repo: str, at: str, path: str) -> Optional[str]:
    """A file's text at a commit; None when it is not there. Anything else git says is an
    error: a file that could not be read is never taken for a file that is not there."""
    r = _git(repo, "show", f"{commit(repo, at)}:{path}")
    if r.returncode == 0:
        return r.stdout.decode("utf-8", "replace")
    said = r.stderr.decode("utf-8", "replace")
    if any(x in said for x in _NOT_THERE):
        return None
    raise GitError(f"git show {path}: {said.strip()[:200] or 'failed'}")


def is_ancestor(repo: str, old: str, new: str) -> bool:
    r = _git(repo, "merge-base", "--is-ancestor", commit(repo, old), commit(repo, new))
    if r.returncode not in (0, 1):
        raise GitError(f"git merge-base: {r.stderr.decode('utf-8', 'replace').strip()[:200] or 'failed'}")
    return r.returncode == 0


def release_tags(repo: str) -> list:
    """Release tags (vX.Y.Z), oldest first by number."""
    tags = [t for t in run(repo, "tag", "--list", "v*").split() if TAG.match(t)]
    return sorted(tags, key=version)


def version(tag: str) -> tuple:
    m = TAG.match(tag if tag.startswith("v") else "v" + tag)
    return tuple(int(x) for x in m.groups()) if m else ()
