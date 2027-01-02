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
# the only commands used
READS = ("rev-parse", "ls-tree", "show", "merge-base", "tag", "rev-list", "cat-file")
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


def _git(repo: str, *args: str, data: Optional[bytes] = None):
    assert args and args[0] in READS, args[:1]
    try:
        return subprocess.run(["git", "--no-replace-objects", "-C", repo, *args], capture_output=True,
                              timeout=120, env=_env(),
                              **({"stdin": subprocess.DEVNULL} if data is None else {"input": data}))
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


# ------------------------------------------------------------------ for the scan (scan.py)

def folders(repo: str) -> list:
    """Where the repository lies: this checkout, git's own folder and the main checkout."""
    out = []
    for what in ("--show-toplevel", "--git-common-dir"):
        r = _git(repo, "rev-parse", what)
        at = r.stdout.decode("utf-8", "replace").strip()
        if r.returncode == 0 and at:
            out.append(os.path.join(repo, at))              # (an absolute path stays as it is)
            if os.path.basename(at) == ".git":
                out.append(os.path.dirname(os.path.abspath(out[-1])))
    if not out:
        raise GitError("not a git repository")
    return out


def is_shallow(repo: str) -> bool:
    return run(repo, "rev-parse", "--is-shallow-repository").strip() != "false"


def between(repo: str, base: str, head: str) -> list:
    """[(commit, [parents])] of every commit `head` has and `base` has not, oldest first."""
    out = run(repo, "rev-list", "--topo-order", "--reverse", "--parents", commit(repo, head), "^" + commit(repo, base))
    return [(row.split()[0], row.split()[1:]) for row in out.splitlines() if row.strip()]


def people(repo: str, at: str) -> set:
    """Every author and committer, as `name <mail>`, of a commit and all before it."""
    out = run(repo, "rev-list", "--format=%an <%ae>%n%cn <%ce>", commit(repo, at))
    return {x for x in out.splitlines() if not re.match(r"commit [0-9a-f]{40}\Z", x)}


def objects(repo: str, ids: list) -> dict:
    """{id: (type, bytes)}. One that is not there is an error, never an empty one."""
    ids, out = list(dict.fromkeys(ids)), {}
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        r = _git(repo, "cat-file", "--batch", data=("\n".join(part) + "\n").encode())
        raw, pos = r.stdout, 0
        for name in part:
            end = raw.find(b"\n", pos)
            head = raw[pos:end].decode("utf-8", "replace").split() if end >= 0 else []
            if r.returncode or len(head) != 3 or not head[2].isdigit():
                raise GitError(f"git could not read {name[:60]}")
            size = int(head[2])
            out[name] = (head[1], raw[end + 1:end + 1 + size])
            if len(out[name][1]) != size:
                raise GitError(f"git could not read {name[:60]}")
            pos = end + 2 + size
    return out


def parts(raw: str) -> tuple:
    """A commit as git keeps it: ([(author or committer, "name <mail>")], what it says). The
    other header lines that carry text (a merged tag's) count as said; a signature does not."""
    head, _, said = raw.partition("\n\n")
    who, extra, skip = [], [], False
    for row in head.split("\n"):
        key, _, val = row.partition(" ")
        if row.startswith(" "):
            if not skip:
                extra.append(val)
            continue
        skip = key.startswith("gpgsig")
        if key in ("author", "committer", "tagger"):
            who.append((key, val.rsplit(">", 1)[0] + ">"))
        elif key not in ("tree", "parent", "encoding", "object", "type", "tag") and not skip:
            extra.append(val)
    return who, "\n".join([said, *extra])


def tags_between(repo: str, base: str, head: str) -> list:
    """[(tag, its object's bytes, b"" when it has none of its own)] of every tag v... on a commit
    `head` has and `base` has not."""
    was, now = (run(repo, "tag", "--list", "v*", "--merged", commit(repo, x)).split() for x in (base, head))
    tags = [t for t in now if t not in set(was)]
    got = objects(repo, ["refs/tags/" + t for t in tags]) if tags else {}
    return [(t, got["refs/tags/" + t][1] if got["refs/tags/" + t][0] == "tag" else b"") for t in tags]


def on_a_remote(repo: str, at: str) -> Optional[bool]:
    """Is the commit on a remote's branch, as last fetched? None when no such branch is known here."""
    if not run(repo, "rev-parse", "--remotes").strip():
        return None
    return not run(repo, "rev-list", "--max-count=1", commit(repo, at), "--not", "--remotes").strip()
