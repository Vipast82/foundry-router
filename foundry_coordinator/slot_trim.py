#!/usr/bin/env python3
"""The part of the slot clean-up (slot_clean.py) that runs ON the slot (v0.181.378).

One file with nothing but the standard library: the coordinator sends it over ssh to the slot's
host (for the bare copy of the game) and into its container (for the checkouts), or, for a user's
own workstation, asks the host for the copy that setup-host.sh installed (slot-access.py `trim`).
It takes one question (JSON) and prints one answer: a line `FOUNDRY-TRIM {json}`, or for `files`,
`list` and `pack` the bytes themselves. It decides nothing about what is safe to delete: the
coordinator proves that first and names every branch, date and commit.

How the history is made shorter. A git repository can hold a list of commits (`shallow`) whose
parents git does not look for. `measure` works out that list from a date: the commits from that
date on stay as they are, and the ones just before them become the ends. `pack` then writes one
new pack with exactly what is left, in a folder of its own, and has git check it as a repository of
its own. Until that check passes nothing in the copy has changed. `swap` puts the list and the
pack in place and only then removes the old packs. Stopped anywhere, the copy is whole: before
`swap` it is the old one, and in `swap` the new pack is there before the first old one goes.
"""
import collections
import contextlib
import glob
import hashlib
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time

MARK = "FOUNDRY-TRIM "
KEEP = "refs/foundry/keep/"            # what the checkouts are on, held in the bare copy
STATE = "foundry-trim.json"            # in the bare copy: the date of the last cut
TMP = "foundry-trim.tmp"
EVIDENCE = "docs/evidence"
SCRATCH = (".plan/tmp", "tmp")
RESULTS = (".sprint.json", ".calls.json", ".baseline.json")       # gate_results.SUFFIXES
OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
DROP = re.compile(r"refs/heads/(?:slot|blender)/(?!_keep$)[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
HOLD = re.compile(r"refs/foundry/keep/[A-Za-z0-9][A-Za-z0-9._/-]{0,150}")


class Fail(Exception):
    pass


class Busy(Fail):
    pass


def _env(**more) -> dict:
    """git's environment: no program a repository names, no automatic clean-up beside ours."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_DIR", "GIT_WORK_TREE"))}
    n = int(env.get("GIT_CONFIG_COUNT") or 0)
    for k, v in (("safe.directory", "*"), ("core.hooksPath", "/dev/null"), ("core.fsmonitor", "false"),
                 ("gc.auto", "0"), ("maintenance.auto", "false"), ("core.longpaths", "true"),
                 ("advice.detachedHead", "false")):
        env[f"GIT_CONFIG_KEY_{n}"], env[f"GIT_CONFIG_VALUE_{n}"] = k, v
        n += 1
    env.update(GIT_CONFIG_COUNT=str(n), LC_ALL="C", GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0", **more)
    return env


def git(repo: str, *args, inp=None, shallow: str = "", rcs=(0,), out=None) -> str:
    """git in `repo`; Fail with its last lines when it ends with a code not in `rcs`. `shallow`
    is another list of history ends to read the repository with."""
    env = _env(**({"GIT_SHALLOW_FILE": shallow} if shallow else {}))
    data = inp.encode() if isinstance(inp, str) else inp
    r = subprocess.run(["git", "-C", repo, *args], env=env, input=data,
                       stdin=None if data is not None else subprocess.DEVNULL,
                       stdout=out if out is not None else subprocess.PIPE, stderr=subprocess.PIPE)
    text = (r.stdout or b"").decode("utf-8", "surrogateescape")
    if rcs is not None and r.returncode not in rcs:
        said = ((r.stderr or b"").decode("utf-8", "replace").strip() or text.strip())[-400:]
        raise Fail(f"git {args[0]} in {repo} ended with {r.returncode}: {said}")
    git.rc, git.err = r.returncode, (r.stderr or b"").decode("utf-8", "replace")
    return text


def common_dir(repo: str) -> str:
    return git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()


def have(repo: str, oids: list) -> set:
    """Which of these commits the repository can read (borrowed ones too)."""
    want = [o for o in dict.fromkeys(oids) if OID.fullmatch(o or "")]
    if not want:
        return set()
    text = git(repo, "cat-file", "--batch-check=%(objectname) %(objecttype)", inp="\n".join(want) + "\n")
    return {x.split()[0] for x in text.splitlines() if x.endswith(" commit")}


def refs(repo: str) -> list:
    """[[name, the commit it leads to]] of every ref that leads to a commit."""
    out = []
    for x in git(repo, "for-each-ref", "--format=%(refname) %(objecttype) %(objectname) %(*objecttype) "
                 "%(*objectname)").splitlines():
        f = x.split(" ")
        if f[1] == "commit":
            out.append([f[0], f[2]])
        elif len(f) > 4 and f[3] == "commit":
            out.append([f[0], f[4]])
    return out


def every_commit(repo: str) -> set:
    """All commits in the repository's files, also those no branch and no log leads to any more, and
    those of the copy it borrows from."""
    return {x[7:] for x in git(repo, "cat-file", "--batch-all-objects", "--unordered",
                               "--batch-check=%(objecttype) %(objectname)").splitlines() if x.startswith("commit ")}


def lone(repo: str, tips: list, elsewhere=()) -> tuple:
    """(commits nothing in `tips` leads to and `elsewhere` does not have, those of them whose files
    are not all there any more): a branch that was pushed over, a stash that was dropped. The
    clean-up would delete them, so the coordinator is told."""
    left = every_commit(repo) - set(elsewhere)
    if left and tips:
        text = git(repo, "rev-list", "--stdin", inp="\n".join(tips) + "\n", rcs=None)
        left -= set(walk(repo, tips)[0] if git.rc else text.split())      # git stops at a parent that is gone
    bad: list = []

    def whole(part: list) -> list:
        git(repo, "rev-list", "--objects", "--no-walk", "--quiet", "--stdin", inp="\n".join(part) + "\n", rcs=None)
        if not git.rc:
            return part
        if git.rc < 0 or re.search(r"memory|input/output|too many open|no space|resource temp|cannot fork", git.err, re.I):
            raise Fail(f"git could not look through {repo}: {git.err.strip()[-200:]}")      # nothing wrong with the commit
        if len(part) == 1:
            bad.extend(part)
            return []
        n = len(part) // 2
        return whole(part[:n]) + whole(part[n:])
    return (whole(sorted(left)) if left else []), bad


def walk(repo: str, oids: list, stop=()) -> tuple:
    """({commit: its parents} from these on back up to those in `stop`, the ones that are not here). Read one
    by one: git's own walk stops at the first that is missing."""
    parents, gone, todo = {}, set(), collections.deque(o for o in oids if OID.fullmatch(str(o)))
    p = subprocess.Popen(["git", "-C", repo, "cat-file", "--batch"], env=_env(), stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        while todo:
            oid = todo.popleft()
            if oid in parents or oid in gone or oid in stop:
                continue
            p.stdin.write(oid.encode() + b"\n")
            p.stdin.flush()
            head = p.stdout.readline().split()
            if len(head) != 3:
                gone.add(oid)
                continue
            data = p.stdout.read(int(head[2]) + 1)
            if head[1] == b"commit":
                parents[oid] = [x[7:].decode() for x in data.split(b"\n\n", 1)[0].split(b"\n") if x.startswith(b"parent ")]
                todo.extend(parents[oid])
    finally:
        p.stdin.close()
        p.stdout.close()
        p.wait()
    return parents, gone


def tar_name(path: str) -> str:
    """What a file is called in the saved copy: signs a name may not have on every machine as %XX (the
    asset library's links in a Blender checkout are called `C:/...`)."""
    return "files/" + re.sub(r'[%\\:*?"<>|\x00-\x1f]', lambda m: f"%{ord(m.group()):02X}", path)


def shallow_of(gitdir: str) -> list:
    try:
        with open(os.path.join(gitdir, "shallow"), encoding="ascii") as f:
            return sorted({x.strip() for x in f if OID.fullmatch(x.strip())})
    except FileNotFoundError:
        return []


def write_shallow(gitdir: str, oids: list) -> None:
    """The list of history ends, the way git writes it itself: a lock file, then a rename."""
    path = os.path.join(gitdir, "shallow")
    lock = path + ".lock"
    with contextlib.suppress(FileNotFoundError):
        if time.time() - os.path.getmtime(lock) > 600:
            os.remove(lock)                           # left by a git that died
    try:
        fd = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        raise Busy(f"git is at work in {gitdir} (shallow.lock)")
    with os.fdopen(fd, "w", encoding="ascii", newline="\n") as f:
        f.write("".join(o + "\n" for o in sorted(set(oids))))
        f.flush()
        os.fsync(f.fileno())
    os.replace(lock, path)


def no_commit_graph(gitdir: str) -> None:
    """git does not read a commit graph of a shortened history, but its check still compares it
    with the commits and fails on the ones that are gone."""
    info = os.path.join(gitdir, "objects", "info")
    with contextlib.suppress(FileNotFoundError):
        remove(os.path.join(info, "commit-graph"))
    wipe(os.path.join(info, "commit-graphs"))


def wipe(path: str) -> None:
    """A folder with all in it. git's own files are read-only, which rmtree on Windows stops at."""
    def again(func, p, _exc) -> None:
        with contextlib.suppress(OSError):
            os.chmod(p, 0o700)
            func(p)
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path, onerror=again)


def remove(path: str) -> None:
    try:
        os.remove(path)
    except PermissionError:                           # git's packs are read-only, which Windows minds
        os.chmod(path, 0o600)
        os.remove(path)


def size_of(path: str) -> int:
    total = 0
    for d, _, names in os.walk(path):
        for n in names:
            with contextlib.suppress(OSError):
                total += os.lstat(os.path.join(d, n)).st_size
    return total


@contextlib.contextmanager
def only_one(path: str, why: str):
    """An exclusive lock on a file, tried once; Busy(why) when somebody holds it."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    f = open(path, "a+b")
    try:
        try:
            if os.name == "nt":
                import msvcrt
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Busy(why)
        yield
    finally:
        f.close()


# ---------------------------------------------------------------- the bare copy, on the host

def serves(q: dict, env: dict) -> None:
    """The slot is this project's now (it may have been moved since the coordinator looked)."""
    want = str(q.get("project") or "").lower()
    now = (env.get("SLOT_PROJECT") or env.get("FOUNDRY_PROJECT") or "animaluprising").lower()
    if want and now != want:
        raise Fail(f"this slot serves {now}, not {want}")


def slot_env(bare: str) -> dict:
    out = {}
    with contextlib.suppress(OSError), open(os.path.join(os.path.dirname(bare), "slot.env"), encoding="utf-8") as f:
        for x in f:
            k, eq, v = x.strip().partition("=")
            if eq and not k.startswith("#"):
                out[k] = v.strip("'\"")
    return out


def state_of(bare: str) -> dict:
    try:
        with open(os.path.join(bare, STATE), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def borrowers(bare: str, lanes: str) -> list:
    """The repositories on the host that read this copy's files: the agent lanes' store. One that the
    container does not show would lose what it borrows."""
    out = []
    for p in sorted(glob.glob(os.path.join(glob.escape(os.path.dirname(bare)), "*"))
                    + (glob.glob(os.path.join(glob.escape(lanes), "*")) if lanes else [])):
        for sub in ("objects", ".git/objects"):
            with contextlib.suppress(OSError), open(os.path.join(p, sub, "info", "alternates"), encoding="utf-8") as f:
                if any(os.path.realpath(x.strip()) == os.path.realpath(os.path.join(bare, "objects")) for x in f):
                    out.append(p.replace("\\", "/"))
    return out


def host_look(q: dict) -> dict:
    bare = q["bare"]
    if git(bare, "rev-parse", "--is-bare-repository").strip() != "true":
        raise Fail(f"{bare} is not the slot's bare copy")
    git(bare, "config", "receive.shallowUpdate", "true")        # a commit without its oldest history can come
    have_refs = refs(bare)
    loose, broken = lone(bare, [o for _, o in have_refs])
    lanes = slot_env(bare).get("SLOT_LANES_ROOT") or ("C:/Foundry/lanes" if os.name == "nt" else "/srv/foundry-lanes")
    return {"refs": have_refs, "loose": loose, "broken": broken, "borrowers": borrowers(bare, lanes),
            "shallow": len(shallow_of(bare)), "bytes": size_of(os.path.join(bare, "objects")),
            "free": shutil.disk_usage(bare).free, "last": state_of(bare),
            "git": git(bare, "version").strip()}


def host_drop(q: dict) -> dict:
    """Remove finished branches, each only while it is still at the commit the coordinator saved. First
    the commits the checkouts are on get a name of their own."""
    gone, moved = [], []
    hold(q["bare"], q["holds"])
    for name, oid in q["refs"]:
        if not DROP.fullmatch(name) or not OID.fullmatch(oid):
            raise Fail(f"{name[:80]} is not a branch the clean-up removes")
        git(q["bare"], "update-ref", "-d", name, oid, rcs=None)
        (moved if git.rc else gone).append(name)
    return {"gone": gone, "moved": moved}


def hold(bare: str, holds: dict) -> None:
    """The commits the checkouts are on stay in the bare copy, whatever branch goes."""
    now = {n: o for n, o in refs(bare) if n.startswith(KEEP)}
    lines = []
    for name, oid in holds.items():
        if not HOLD.fullmatch(name) or ".." in name or not OID.fullmatch(oid):
            raise Fail(f"{name[:80]} is not a name the clean-up keeps a commit under")
        if now.get(name) != oid:
            lines.append(f"update {name} {oid}\n")
    # the new names first: a commit is never without one
    if lines:
        git(bare, "update-ref", "--stdin", inp="".join(lines))
    old = [f"delete {n} {o}\n" for n, o in now.items() if n not in holds]
    if old:
        git(bare, "update-ref", "--stdin", inp="".join(old))


def ends(bare: str, tips: list, cut: float, stash=()) -> dict:
    """Where the history ends for a cut at `cut`. Every commit from then on keeps its own parents,
    so whether one is an ancestor of another stays readable among them; their older parents, and
    an older commit a branch or a checkout is on, are the ends. An end that was one before and is
    newer than the cut stays one (a push that was repaired). A stash keeps its parents whatever its
    age: git reads one only with them."""
    old, parents, new = set(shallow_of(bare)), {}, set()
    for x in git(bare, "rev-list", "--timestamp", "--parents", "--stdin", inp="\n".join(tips) + "\n").splitlines():
        ts, oid, *up = x.split()
        parents[oid] = up
        if int(ts) >= cut:
            new.add(oid)
    new |= set(stash) & set(parents) - old
    last = {p for o in new for p in parents[o] if p not in new} | (set(tips) - new) | (new & old)
    return {"shallow": sorted(o for o in last if parents.get(o) or o in old),
            "kept": len(new | last), "gone": len(parents) - len(new | last)}


def host_clear(q: dict) -> dict:
    """What a clean-up that stopped after `pack` left: the shorter copy that never took its place."""
    wipe(os.path.join(q["bare"], TMP))
    return {"ok": True}


def half_packs(bare: str) -> set:
    return set(glob.glob(os.path.join(glob.escape(bare), "objects", "pack", "tmp_*")))


def host_pack(q: dict) -> dict:
    """The copy with the shorter history, made beside the old one and checked. Nothing of the old
    one changes, except which commits are held for the checkouts. Nothing stays when it fails."""
    before = half_packs(q["bare"])
    for p in before:                                  # of a git that was killed; a pack in work is younger
        with contextlib.suppress(OSError):
            if time.time() - os.path.getmtime(p) > 86400:
                remove(p)
    done = {}
    try:
        done = _pack(q)
        return done
    finally:
        if not done.get("ready"):
            for p in half_packs(q["bare"]) - before:
                with contextlib.suppress(OSError):
                    remove(p)
            wipe(os.path.join(q["bare"], TMP))


def _pack(q: dict) -> dict:
    bare, cut = q["bare"], float(q["cut"])
    spare, worth = int(q.get("spare", 2 << 30)), int(q.get("worth", 1 << 30))
    if not math.isfinite(cut) or spare < 0 or worth < 0:
        raise Fail("the question names no date or room that can be used")
    tmp = os.path.join(bare, TMP)
    wipe(tmp)
    hold(bare, q["holds"])
    have_refs = refs(bare)
    tips = sorted({o for _, o in have_refs})
    if shallow_of(bare):                              # shortened by hand once: a branch from before it can come
        git(bare, "config", "receive.shallowUpdate", "true")
    size, free = size_of(os.path.join(bare, "objects")), shutil.disk_usage(bare).free
    got = {"bytes": size, "free": free}
    if not tips:
        return {**got, "skip": "the copy has no branch yet"}
    plan = ends(bare, tips, cut, q.get("stash") or [])
    got.update(kept=plan["kept"], gone=plan["gone"])
    os.makedirs(tmp)
    ends_file = os.path.join(tmp, "shallow")
    with open(ends_file, "w", encoding="ascii", newline="\n") as f:
        f.write("".join(o + "\n" for o in plan["shallow"]))
    use = int(git(bare, "rev-list", "--disk-usage", "--objects", "--all", shallow=ends_file).strip() or 0)
    got["need"] = need = int(use * 1.05) + spare
    if size - use < worth:
        return {**got, "skip": "nothing worth cutting", "small": True}
    if free < need:
        return {**got, "skip": f"the shorter copy needs {need / 2 ** 30:.1f} GB free beside the old one, and "
                               f"{free / 2 ** 30:.1f} GB is free"}
    packs = sorted(os.path.basename(p)[:-5] for p in glob.glob(os.path.join(glob.escape(bare), "objects/pack/pack-*.pack"))
                   if not os.path.exists(p[:-5] + ".keep"))
    probe = os.path.join(tmp, "probe.git")
    git(bare, "init", "-q", "--bare", probe)
    git(bare, "pack-objects", "--all", "--reflog", "--indexed-objects", "--non-empty", "--delta-base-offset", "-q",
        os.path.join(probe, "objects", "pack", "pack"), inp="", shallow=ends_file)
    write_shallow(probe, plan["shallow"])
    git(probe, "update-ref", "--stdin", inp="".join(f"create {n} {o}\n" for n, o in have_refs))
    git(probe, "fsck", "--full", "--no-dangling", "--no-progress")
    with open(os.path.join(tmp, "plan.json"), "w", encoding="utf-8") as f:
        json.dump({"refs": have_refs, "packs": packs, "shallow": plan["shallow"], "cut": cut}, f)
    return {**got, "ready": True, "shallow": plan["shallow"]}


def host_swap(q: dict) -> dict:
    """Put the checked copy in place, then remove the old packs."""
    bare, grace = q["bare"], float(q.get("grace", 3600))
    if not 0 <= grace < 1e9:
        raise Fail("the question names no time that can be used")
    tmp = os.path.join(bare, TMP)
    try:
        with open(os.path.join(tmp, "plan.json"), encoding="utf-8") as f:
            plan = json.load(f)
    except (OSError, ValueError):
        raise Fail("the shorter copy that was made is not there any more")
    if sorted(map(tuple, refs(bare))) != sorted(map(tuple, plan["refs"])):
        wipe(tmp)
        raise Busy("something was pushed to the slot meanwhile")
    into, made = os.path.join(bare, "objects", "pack"), os.path.join(tmp, "probe.git", "objects", "pack")
    names = sorted(os.listdir(made), key=lambda n: n.endswith(".idx"))      # git reads a pack by its index
    new = {n.rsplit(".", 1)[0] for n in names}
    git(bare, "config", "receive.shallowUpdate", "true")        # a branch from before the cut can come
    for n in names:
        if not os.path.exists(os.path.join(into, n)):
            os.replace(os.path.join(made, n), os.path.join(into, n))
    write_shallow(bare, plan["shallow"])
    no_commit_graph(bare)
    with open(os.path.join(bare, STATE + ".new"), "w", encoding="utf-8") as f:
        json.dump({"cut": plan["cut"], "ts": time.time(), "by": str(q.get("by") or "")[:60]}, f)
    os.replace(os.path.join(bare, STATE + ".new"), os.path.join(bare, STATE))
    for p in glob.glob(os.path.join(glob.escape(into), "multi-pack-index*")):
        wipe(p) if os.path.isdir(p) else remove(p)
    for name in plan["packs"]:
        if name in new or os.path.exists(os.path.join(into, name + ".keep")):
            continue
        for ext in (".idx", ".pack", ".rev", ".bitmap", ".mtimes"):
            with contextlib.suppress(FileNotFoundError):
                remove(os.path.join(into, name + ext))
    wipe(tmp)
    # a branch pushed in these moments may have counted on what just went: it goes too, and the
    # next push of it sends all of it again. Before `prune`, which stops at such a branch
    lost, was = [], {n: o for n, o in plan["refs"]}

    def look_again() -> None:
        for n, o in refs(bare):
            if was.get(n) != o:
                git(bare, "rev-list", "--objects", "--quiet", o, rcs=None)
                if git.rc:
                    git(bare, "update-ref", "-d", n, o, rcs=None)
                    lost.append(n)
    look_again()
    git(bare, "prune-packed", "-q")
    old = f"--expire={int(time.time() - grace)}"
    git(bare, "prune", old, rcs=None)
    if git.rc:                                        # one more came just then
        look_again()
        git(bare, "prune", old)
    return {"bytes": size_of(os.path.join(bare, "objects")), "free": shutil.disk_usage(bare).free, "lost": lost}


def host_check(q: dict) -> dict:
    git(q["bare"], "fsck", "--connectivity-only", "--no-dangling", "--no-progress")
    return {"ok": True}


# ---------------------------------------------------------------- the checkouts, in the container

def checkouts(q: dict) -> list:
    """[(path, kind)]: Studio's, the Blender ones, and the agent lanes' store when it is there."""
    home = os.path.expanduser("~")
    out = [(q["repo"], "studio")] if q.get("repo") else []
    out += [(p, "blender") for p in sorted(glob.glob(os.path.join(home, "work", "blender*")))]
    if q.get("store"):
        out.append((q["store"], "lanes"))
    out = [(p.replace("\\", "/"), k) for p, k in out
           if os.path.exists(os.path.join(p, "objects" if k == "lanes" else ".git"))]
    game = source_of(q["repo"]) if (q["repo"].replace("\\", "/"), "studio") in out else ""
    return [(p, k) for p, k in out if k != "blender" or not game or of_game(p, game)]


def of_game(path: str, game: str) -> bool:
    """This checkout takes its commits from the game's bare copy, or reads its files. One of another
    repository is not touched."""
    src = source_of(path)
    if not src or src == game:
        return True
    same = [src]
    with contextlib.suppress(OSError), open(os.path.join(common_dir(path), "objects", "info", "alternates"), encoding="utf-8") as f:
        same += [os.path.dirname(x.strip()) for x in f if x.strip()]
    return any(os.path.realpath(x) in (os.path.realpath(game), os.path.realpath(common_dir(game))) for x in same) \
        if os.path.isdir(game) else True


@contextlib.contextmanager
def alone(path: str):
    """No Blender job runs in this checkout (slot_blender.py's lock of it)."""
    m = re.fullmatch(r"blender(?:-(\d+))?", os.path.basename(path))
    if not m or os.name == "nt":
        yield
        return
    name = "blender.lock" if not m.group(1) else f"blender-{m.group(1)}.lock"
    with only_one(os.path.join(os.path.expanduser("~"), "locks", name), f"a Blender job runs in {path}"):
        yield


def of(q: dict) -> str:
    if q["repo"] not in [p for p, _ in checkouts(q["all"])]:
        raise Fail(f"{q['repo']} is not a checkout of this slot")
    return q["repo"]


def source_of(repo: str) -> str:
    """The bare copy a checkout takes its commits from, as this side sees it."""
    return git(repo, "config", "--get", "remote.origin.url", rcs=(0, 1)).strip()


def log_files(gitdir: str) -> list:
    """The logs of where HEAD and the branches were before, the worktrees' own ones too."""
    out = [os.path.join(d, n) for d, _, names in os.walk(os.path.join(gitdir, "logs")) for n in names]
    for base in glob.glob(os.path.join(glob.escape(gitdir), "worktrees", "*", "logs")):
        out += [os.path.join(d, n) for d, _, names in os.walk(base) for n in names]
    return out


def logged(repo: str, stash: bool) -> list:
    """The commits the checkout's own logs name."""
    gitdir, out = common_dir(repo), []
    for p in log_files(gitdir):
        if (os.path.relpath(p, gitdir).replace("\\", "/") == "logs/refs/stash") != stash:
            continue
        with open(p, encoding="utf-8", errors="replace") as f:
            out += [o for x in f if x.count(" ") > 2 for o in x.split(" ", 2)[:2]]
    return sorted(have(repo, out))


def learn_ends(path: str) -> None:
    """The checkout reads the bare copy's files, also one that was made as a full copy. The bare copy
    may have more history ends than a checkout that was not used since (a branch from before the cut
    came): without them the checkout cannot read what it fetches."""
    src = source_of(path)
    if not src or not os.path.isdir(src):
        return
    gitdir = common_dir(path)
    alt = os.path.join(gitdir, "objects", "info", "alternates")
    if not os.path.exists(alt):
        os.makedirs(os.path.dirname(alt), exist_ok=True)
        with open(alt, "w", encoding="utf-8", newline="\n") as f:
            f.write(os.path.join(common_dir(src), "objects").replace("\\", "/") + "\n")
    mine, theirs = shallow_of(gitdir), shallow_of(common_dir(src))
    if set(theirs) - set(mine):
        write_shallow(gitdir, mine + theirs)
        no_commit_graph(gitdir)


def box_look(q: dict) -> dict:
    out, copies = [], {}
    for path, kind in checkouts(q):
        with alone(path):
            learn_ends(path)
            named = [r for r in refs(path) if not r[0].startswith("refs/remotes/")]
            heads = [x[5:] for x in git(path, "worktree", "list", "--porcelain").splitlines() if x.startswith("HEAD ")]
            on = [["stash", o] for o in logged(path, True)] + [["HEAD", o] for o in heads if set(o) != {"0"}] + named
            src = source_of(path)
            there = have(src, [o for _, o in on]) if src and os.path.isdir(src) else set()
            before = logged(path, False) + [o for n, o in refs(path) if n.startswith("refs/remotes/")]
            if src and os.path.isdir(src) and src not in copies:
                copies[src] = every_commit(src)
            loose, broken = lone(path, sorted(have(path, [o for _, o in on] + before)), copies.get(src) or ())
            out.append({"path": path, "kind": kind, "on": on, "there": sorted(there), "source": src,
                        "before": before, "loose": loose, "broken": broken})
    return {"checkouts": out}


def box_walk(q: dict) -> dict:
    """{commit: its parents} from these commits on back up to the ones in `stop` (the main branch), and
    `ends`: those that git knows here as the ends of a shortened history."""
    repo = of(q)
    parents, gone = walk(repo, q["oids"], set(q["stop"]))
    return {"parents": parents, "ends": sorted(set(shallow_of(common_dir(repo))) & {o for o, up in parents.items() if gone & set(up)})}


def box_list(q: dict) -> None:
    """The ids of all that the commits `want` are made of, one a line on stdout. The history is not
    followed past the commits in `stop`, whose parents may be gone; what `known` has is left out."""
    repo = of(q)
    parents = walk(repo, q["want"], set(q["stop"]))[0]
    here = have(repo, [p for up in parents.values() for p in up])
    cut = {o for o, up in parents.items() if set(up) - here}
    with tempfile.TemporaryDirectory(prefix="foundry-trim-") as tmp:
        ends_file = os.path.join(tmp, "shallow")
        with open(ends_file, "w", encoding="ascii", newline="\n") as f:
            f.write("".join(o + "\n" for o in sorted({*shallow_of(common_dir(repo)), *have(repo, q["stop"]), *cut})))
        for x in git(repo, "rev-list", "--objects", "--stdin", shallow=ends_file,
                     inp="\n".join(q["want"] + ["^" + o for o in sorted(have(repo, q["known"]))]) + "\n").splitlines():
            sys.stdout.buffer.write(x[:40].encode() + b"\n")


def box_pack(q: dict) -> None:
    """Those of these files, folders and commits (`ids`) that are here, as a pack on stdout."""
    if not all(OID.fullmatch(str(o)) for o in q["ids"]):
        raise Fail("the question names something that is no id")
    repo = of(q)
    here = [x.split()[0] for x in git(repo, "cat-file", "--batch-check=%(objectname)", inp="".join(o + "\n" for o in q["ids"]))
            .splitlines() if not x.endswith(" missing")]
    git(repo, "pack-objects", "--stdout", "--delta-base-offset", "-q", out=sys.stdout.buffer, inp="".join(o + "\n" for o in here))


def status(repo: str) -> list:
    """[[state, path]] of every changed, staged and untracked file."""
    text = git(repo, "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all")
    return [[x[:2], x[3:]] for x in text.split("\0") if x]


def box_files(q: dict) -> None:
    """The changed and untracked files as a tar on stdout. The last member lists every one with
    its size and hash, also those the workstation has already (`known`: path -> hash), which are
    not sent again."""
    repo, rows = of(q), []
    with alone(repo), tarfile.open(fileobj=sys.stdout.buffer, mode="w|", errors="surrogateescape") as tf:
        for state, path in status(repo):
            full, row = os.path.join(repo, path), {"path": path, "state": state}
            rows.append(row)
            if os.path.islink(full):
                src = io.BytesIO(os.readlink(full).encode("utf-8", "surrogateescape"))
                row["link"] = True
            elif os.path.isfile(full):
                src = open(full, "rb")
            else:                                     # deleted, or a repository inside this one
                row["none"] = True
                continue
            with src:
                h = hashlib.sha256()
                for part in iter(lambda: src.read(1 << 20), b""):
                    h.update(part)
                row.update(size=src.tell(), sha=h.hexdigest())
                if q["known"].get(path) == row["sha"]:
                    continue
                row["sent"] = True
                ti = tarfile.TarInfo(tar_name(path))
                ti.size = row["size"]
                with contextlib.suppress(OSError):
                    ti.mtime = int(os.lstat(full).st_mtime)
                src.seek(0)
                tf.addfile(ti, src)                   # one that changed just now fails the comparison there
        data = json.dumps(rows).encode()
        ti = tarfile.TarInfo("manifest.json")
        ti.size = len(data)
        tf.addfile(ti, io.BytesIO(data))


def is_open(name: str, ids: list) -> bool:
    return any(re.match(re.escape(i) + r"(?![A-Za-z0-9])", name, re.I) for i in ids)


def box_sparse(q: dict) -> dict:
    """The checkouts without old evidence: the tracked files stay in git, only their copies on the
    disk go. An open sprint's own stay, and so does every file somebody changed. With `whole`
    nothing is left out, and Studio's checkout, where the tests run, is made whole again when it was
    thinned before; the Blender ones stay as they are."""
    done = []
    for path, kind in checkouts(q["all"]):
        if kind == "lanes":
            continue
        if q.get("whole"):
            if kind != "studio":
                continue                         # v0.181.424: no test reads evidence there
            # v0.181.389: the project keeps its evidence on the slot (a spec may read any of
            # it): a checkout an earlier clean-up thinned gets its files back
            if git(path, "config", "--get", "core.sparseCheckout", rcs=None).strip() == "true":
                with alone(path):
                    git(path, "sparse-checkout", "disable")
                done.append(path)
            continue
        if not git(path, "ls-tree", "HEAD", EVIDENCE, rcs=None).strip():
            continue
        want = ["/*", f"!/{EVIDENCE}/"] + [f"/{EVIDENCE}/{i}/" for i in sorted(q["open"])]
        with alone(path):
            # a file somebody put into the index and has not committed is not old evidence
            want += ["/" + re.sub(r"([\\*?\[\]])", r"\\\1", p) for s, p in status(path)
                     if s[0] in "AMTC" and p.startswith(EVIDENCE + "/") and "\n" not in p
                     and not any(p.startswith(f"{EVIDENCE}/{i}/") for i in q["open"])]
            on = git(path, "config", "--get", "core.sparseCheckout", rcs=None).strip() == "true"
            if on and git(path, "sparse-checkout", "list", rcs=None).split("\n")[:-1] == want:
                continue
            git(path, "sparse-checkout", "set", "--no-cone", "--stdin", inp="\n".join(want) + "\n")
            done.append(path)
    return {"done": done}


def box_scratch(q: dict) -> dict:
    """Empty `.plan/tmp` and `tmp`, except what git tracks, an open sprint's files, the gate results
    from after the cut (a later gate carries their passes) and a repository somebody made in there."""
    n = freed = 0
    for path, kind in checkouts(q["all"]):
        if kind == "lanes":
            continue
        with alone(path):
            tracked = set(git(path, "ls-files", "-z", "--", *SCRATCH).split("\0"))
            for top in SCRATCH:
                root = os.path.join(path, *top.split("/"))
                if os.path.islink(root) or not os.path.isdir(root):
                    continue
                repos = tuple(d + os.sep for d, dirs, names in os.walk(root) if ".git" in dirs + names)
                for d, dirs, names in os.walk(root, topdown=False):
                    if (d + os.sep).startswith(repos):
                        continue
                    inside = os.path.relpath(d, root).replace("\\", "/").split("/")
                    for name in names + [x for x in dirs if os.path.islink(os.path.join(d, x))]:
                        full = os.path.join(d, name)
                        if os.path.relpath(full, path).replace("\\", "/") in tracked \
                                or any(is_open(x, q["open"]) for x in inside + [name]):
                            continue
                        with contextlib.suppress(OSError):
                            st = os.lstat(full)
                            if inside[0] == "gate" and name.endswith(RESULTS) and st.st_mtime >= float(q["cut"]):
                                continue
                            remove(full)
                            n, freed = n + 1, freed + st.st_size
                    if d != root:
                        with contextlib.suppress(OSError):
                            os.rmdir(d)               # only an empty one goes
    return {"files": n, "bytes": freed}


def box_cut(q: dict) -> dict:
    """The checkouts get the bare copy's new history ends, and keep only what they do not borrow."""
    if not all(OID.fullmatch(str(o)) for o in q["shallow"]):
        raise Fail("the question names an end that is no commit")
    for path, kind in checkouts(q["all"]):
        with alone(path):
            learn_ends(path)
            gitdir, src = common_dir(path), source_of(path)
            if src and os.path.isdir(src) and kind != "lanes":
                git(path, "fetch", "-q", "--prune", "origin", "+refs/heads/*:refs/remotes/origin/*")
            base = os.path.join(gitdir, "logs")
            logs = [os.path.relpath(os.path.join(d, n), base).replace("\\", "/") for d, _, names in os.walk(base) for n in names]
            for name in logs:
                if name != "refs/stash":
                    git(path, "reflog", "expire", "--expire=now", "--expire-unreachable=now", name, rcs=None)
            for p in log_files(gitdir):
                if not p.startswith(base + os.sep):   # a worktree's own: all of it was proved
                    with contextlib.suppress(OSError):
                        os.truncate(p, 0)
            if kind == "lanes":
                git(path, "config", "receive.shallowUpdate", "true")      # a lane from before the cut can come
            write_shallow(gitdir, q["shallow"])
            no_commit_graph(gitdir)
            # a staged file whose content came from an old commit is nowhere else then
            trees = [x[9:] for x in git(path, "worktree", "list", "--porcelain").splitlines() if x.startswith("worktree ")]
            staged = [x.split()[3] for w in trees if os.path.exists(os.path.join(w, ".git"))
                      for x in git(w, "diff-index", "--cached", "--no-renames", "HEAD", rcs=None).splitlines()
                      if x.startswith(":") and x.split()[1] != "160000" and set(x.split()[3]) != {"0"}]
            staged = [x.split()[0] for x in git(path, "cat-file", "--batch-check", inp="".join(o + "\n" for o in staged))
                      .splitlines() if x.endswith(tuple("0123456789")) and " blob " in x]
            git(path, "repack", "-a", "-d", "-l", "-q", "--no-write-bitmap-index")
            git(path, "prune-packed", "-q")
            git(path, "prune", "--expire=now")
            write_shallow(gitdir, q["shallow"])       # prune forgets the ends nothing here leads to yet
            if staged:
                git(path, "pack-objects", "-q", os.path.join(gitdir, "objects", "pack", "pack"), inp="\n".join(staged) + "\n")
    return {"ok": True}


def box_check(q: dict) -> dict:
    """git's check of every checkout, a fetch, and what git says is changed in it."""
    out = {}
    for path, kind in checkouts(q["all"]):
        with alone(path):
            learn_ends(path)
            if kind != "lanes" and os.path.isdir(source_of(path)):
                git(path, "fetch", "-q", "origin", "+refs/heads/*:refs/remotes/origin/*")
            git(path, "fsck", "--connectivity-only", "--no-dangling", "--no-progress")
            out[path] = status(path) if kind != "lanes" else []
    return {"status": out}


def box_still(q: dict) -> dict:
    """Answered only when no step of a clean-up runs in here any more."""
    return {"ok": True}


HOST = {"look": host_look, "drop": host_drop, "pack": host_pack, "swap": host_swap, "check": host_check, "clear": host_clear}
BOX = {"look": box_look, "still": box_still, "walk": box_walk, "list": box_list, "pack": box_pack, "files": box_files, "sparse": box_sparse,
       "scratch": box_scratch, "cut": box_cut, "check": box_check}


def main(question: str, bare: str = "") -> int:
    """`bare`: the host's own answer to where the copy is (slot-access.py); then only its half runs."""
    raw = False
    try:
        q = json.loads(question)
        if bare:                                      # a user's own workstation asks: its margins are not smaller
            q["bare"], q["side"] = bare, "host"
            for k, least in (("spare", 2 << 30), ("worth", 0), ("grace", 3600)):
                if k in q:
                    q[k] = max(least, q[k])
        ops = HOST if q["side"] == "host" else BOX
        raw = ops is BOX and q["op"] in ("list", "pack", "files")
        # asked with every question: the slot may be given to another project between two of them
        if ops is HOST:
            env = slot_env(q["bare"])
            serves(q, env) if env else None
        else:
            serves(q, dict(os.environ) if os.name != "nt" else {**slot_env(q.get("source") or ""), **os.environ})
        lock = os.path.join(q["bare"] if ops is HOST else os.path.join(os.path.expanduser("~"), "locks"), "foundry-trim.lock")
        with only_one(lock, "a clean-up from before still runs on the slot"):
            got = ops[q["op"]](q)
    except Exception as e:                                       # noqa: BLE001 (one answer, always)
        got = {"error": (str(e) if isinstance(e, Fail) else f"{type(e).__name__}: {e}")[:600], "busy": isinstance(e, Busy)}
        if raw:
            sys.stdout.flush()
            print(MARK + json.dumps(got), file=sys.stderr, flush=True)
            return 1
    if not raw:
        print(MARK + json.dumps(got), flush=True)
    return 1 if got and got.get("error") else 0


if __name__ == "__main__" and len(sys.argv) == 3 and sys.argv[1] == "--bare":
    sys.exit(main(sys.stdin.read(4 << 20), sys.argv[2]))
