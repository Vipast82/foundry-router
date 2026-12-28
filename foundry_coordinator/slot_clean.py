"""The automatic clean-up of an idle Studio slot (v0.181.378).

A slot's disk filled with three things nobody needs there: the whole history of the game (years of
evidence pictures), the branches of finished sprints, and old evidence and scratch files in its
checkouts. The coordinator now clears them by itself: after a sprint on the slot ended, and once a
day, while no lane is bound to the slot and nothing holds it. The setting is `slot_cleanup`;
`slot_history_days` says how much history stays.

The steps, in this order. The first that fails ends the clean-up: the slot stays as usable as it
was, and the status board says which step it was and why.

  look      what is on the slot: branches, checkouts, sizes.
  save      every changed or untracked file of every checkout goes to
            <state>/slot-saves/<slot>/<time>/ on this machine, and is checked there by number,
            size and hash.
  prove     every commit a branch, a checkout or a checkout's log names is on this machine with
            all its history. One that no branch here holds goes into a backup file first, which is
            read back from the file before it counts.
  branches  `slot/<sprint>` of a finished sprint and `blender/<worktree>` of a track that is gone are
            removed, each only while it is still at the commit that was proved. Never slot/_keep, never
            an open sprint's.
  evidence  the checkouts drop docs/evidence, except the open sprints' own folders.
  scratch   `.plan/tmp` and `tmp` are emptied, except the open sprints' files and the gate results
            whose passes a later gate may still carry.
  pack      the copy with the shorter history is made beside the old one and checked.
  cut       the checkouts get the new history ends; the checked copy takes the old one's place.
  check     git's own check on the copy and on every checkout, their changes compared with those
            from before, one push and one fetch.

The history is never cut later than the start of an open sprint or the commit it started from
(less an hour). A branch from before the cut is still accepted afterwards: slots.push_game sees the
slot refuse it and sends the commits it lacks.

Everything runs in a worker thread that holds the slot's lock (`slot:<id>`, as the task CLEANER), so
a gate waits for it, and all of the slot's Blender jobs on this machine. Between two steps it gives
way to a track that was started on the slot, and carries on another time. One slot of a
project is cleaned at a time, the first one alone a day before the others, and none while another
one's last clean-up failed after its history was touched (after three such days in a row it holds
only itself back).

What a slot answers is not trusted: a commit it names is a full id and nothing else, what it sends
has a limit, a saved file has an ordinary name, and a commit goes into the slot's copy only when
the checkout that is on it sent all of it.

The full copy of the game on this machine is only read: no branch, no commit and no file of it is
written or removed here.
"""

from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
from typing import Optional

import foundry_platform as _plat

from . import full_copy
from . import procjob
from . import slot_trim as T
from . import slots as SL
from . import states as S
from .automation import get as auto_get

CLEANER = "_clean"                      # who holds the slot's lock meanwhile
BY_HAND = "_clean_by_hand"
EVERY_S = 24 * 3600.0
AFTER_SPRINT_S = 3600.0                 # after a sprint ended there: at most once an hour
BUSY_AGAIN_S = 1800.0
FIRST_ALONE_S = 24 * 3600.0             # the project's first cleaned slot: the others wait a day
SETTLE_S = 600.0                        # a coordinator that just started leaves the slots alone
STEP_S = 6 * 3600                       # one step's limit (packing a large copy on a small host)
MARGIN_S = 3600                         # clocks of two machines
BEAT_S = 600.0                          # how often the host's lease is renewed meanwhile
ANSWER_MAX = 64 << 20                   # what the slot may say in one answer
STREAM_MAX = 8 << 30                    # and send in one stream (a checkout's changed files, its own commits)
SAVES_MAX = 40 << 30                    # all that is kept of one slot
ROOM = 2 << 30                          # stays free on this machine's disk
CHECKOUTS_MAX = 40
SILENT_S = 1800.0                       # a slot that broke off and does not answer: given up after this
AGAIN_S = 60.0
LIST_MAX = 256 << 20                    # the names of the files its own commits are made of
END, SHA = "its history ends at: ", "sha256 of commits.bundle: "
CHAIN_MAX = 40                          # backup files that are read one after another
HOLDS_BACK = 3                          # so often in a row a slot that failed in the cut holds the others back
STEPS = ("look", "save", "prove", "branches", "evidence", "scratch", "pack", "cut", "check")
DEEP = ("cut", "check")                 # a failure from here on holds the other slots back
_NO_WINDOW = _plat.NO_WINDOW


class Stop(Exception):
    """The clean-up ends here. `busy`: nothing is wrong, it is tried again soon. `broken`: the call
    broke off, and what it started may still run on the slot."""

    def __init__(self, why: str, busy: bool = False, broken: bool = False):
        super().__init__(why)
        self.busy, self.broken = busy, broken


# ---------------------------------------------------------------- asking the slot

def _source() -> str:
    with open(T.__file__, encoding="utf-8") as f:
        return f.read()


def _call(slot: dict, side: str, q: dict) -> tuple:
    """(argv, stdin) of one question to slot_trim.py on the slot."""
    text = json.dumps({**q, "side": side})
    if side == "host" and SL.limited(slot):
        return SL.word_argv(slot, "trim"), text.encode()        # setup-host.sh's own copy of the file
    py = str(slot.get("python") or "python3") if slot.get("os") == "windows" else "python3"
    data = (_source() + f"\nsys.exit(main({json.dumps(text)}))\n").encode()
    argv = [py, "-I", "-"]
    return (SL.host_argv(slot, argv) if side == "host" else SL.exec_argv(slot, argv, interactive=True)), data


def _talk(argv: list, data: bytes, out, timeout: float, most: int) -> tuple:
    """(exit code, what it said) of one call. Its output goes to `out`, or into the text; more than
    `most` bytes end the call: what a slot sends must not fill this machine's memory or disk."""
    p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         creationflags=_NO_WINDOW)
    text, tail, bad = [], [b""], []

    def give() -> None:
        try:
            p.stdin.write(data)
            p.stdin.close()
        except (OSError, ValueError):
            pass

    def take() -> None:
        n = 0
        try:
            for part in iter(lambda: p.stdout.read1(1 << 20), b""):
                n += len(part)
                if n > most:
                    raise Stop(f"the slot sent more than {most / 2 ** 30:.1f} GB in one answer, more than there is room for")
                text.append(part) if out is None else out.write(part)
        except (Stop, OSError, ValueError) as e:
            bad.append(e)
            p.kill()
            p.stdout.close()                             # what still writes there ends too

    def hear() -> None:
        for part in iter(lambda: p.stderr.read1(1 << 16), b""):
            tail[0] = (tail[0] + part)[-(1 << 18):]

    threads = [threading.Thread(target=f, daemon=True) for f in (give, take, hear)]
    for th in threads:
        th.start()
    end = time.monotonic() + timeout
    try:
        threads[1].join(timeout)
        threads[2].join(5 if bad else max(0.0, end - time.monotonic()))
        p.wait(max(1.0, end - time.monotonic()))
    except subprocess.TimeoutExpired:
        p.kill()
        raise Stop(f"the slot did not finish within {int(timeout) // 60} minutes", broken=True) from None
    if bad:
        raise Stop(str(bad[0]) if isinstance(bad[0], Stop) else f"{type(bad[0]).__name__}: {bad[0]}"[:300], broken=True)
    return p.returncode, (b"".join(text) + b"\n" + tail[0]).decode("utf-8", "replace")


def _room(path: str) -> int:
    """How much may be written beside `path`: Stop when this machine's disk is nearly full."""
    left = shutil.disk_usage(os.path.dirname(os.path.abspath(path))).free - ROOM
    if left <= 0:
        raise Stop(f"this machine has less than {ROOM >> 30} GB free on the disk of {os.path.dirname(path)}")
    return min(STREAM_MAX, left)


def ask(slot: dict, side: str, op: str, out=None, timeout: float = STEP_S, **q) -> dict:
    """One step on the slot: its answer. `out` takes the bytes of a `pack` or `files` answer. Stop
    with the slot's own words when it did not work."""
    argv, data = _call(slot, side, {**(slot.get("asked_for") or {}), **q, "op": op})
    try:
        rc, said = _talk(argv, data, out, timeout, ANSWER_MAX if out is None else _room(out.name))
    except OSError as e:
        raise Stop(f"{type(e).__name__}: {e}"[:300]) from None
    for line in reversed(said.splitlines()):
        if line.startswith(T.MARK):
            try:
                got = json.loads(line[len(T.MARK):])
            except ValueError:
                break
            if got.get("error"):
                raise Stop(str(got["error"])[:500], busy=bool(got.get("busy")))
            return got
    if out is not None and rc == 0:
        return {}
    if side == "host" and SL.limited(slot) and "not one of Foundry's slot commands" in said:
        raise Stop("the slot's host is older than v0.181.378 and cannot clean up for a user's workstation: its "
                   "administrator runs setup-host.sh --repair on it")
    raise Stop(f"the slot gave no answer (exit {rc}): {said.strip()[-300:]}{SL.denied(slot, said)}",
               broken=True)


def full_ids(*lists) -> None:
    """Every commit a slot names is a full id. Anything else (`HEAD`, `--`, a short id) would mean
    something to git on this machine that the slot must not decide."""
    for x in lists:
        for o in x:
            if not isinstance(o, str) or not T.OID.fullmatch(o):
                raise Stop(f"the slot named something that is no commit: {str(o)[:60]!r}")


# ---------------------------------------------------------------- the proof on this machine

def _git(repo: str, *args, inp: str = "", timeout: float = STEP_S, rcs=(0,)) -> str:
    r = subprocess.run(["git", "-C", repo, *args], input=inp.encode(), stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, timeout=timeout, creationflags=_NO_WINDOW,
                       env={**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1", "LC_ALL": "C"})
    if rcs is not None and r.returncode not in rcs:
        raise Stop(f"git {args[0]} on this machine: " + (r.stderr or r.stdout).decode("utf-8", "replace").strip()[-300:])
    return r.stdout.decode("utf-8", "replace")


def beside(repo: str, folder: str) -> str:
    """An empty bare repository in `folder` that reads `repo`'s objects and writes only its own: what
    is looked at or put together here never touches the project's repository."""
    objs = _git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").strip() + "/objects"
    _git(os.path.dirname(folder) or ".", "init", "-q", "--bare", folder)
    with open(os.path.join(folder, "objects", "info", "alternates"), "w", encoding="utf-8", newline="\n") as f:
        f.write(objs.replace("\\", "/") + "\n")
    full_copy.carry(repo, folder)          # a copy that lacks old files knows where they are
    return folder


def _has(repo: str, oids) -> set:
    full_ids(oids)
    want = sorted(set(oids))
    if not want:
        return set()
    text = _git(repo, "cat-file", "--batch-check=%(objectname) %(objecttype)", inp="\n".join(want) + "\n")
    return {x.split()[0] for x in text.splitlines() if x.endswith(" commit")}


def _whole(repo: str, oids, known=()) -> str:
    """'' when every one of these commits is there with everything it needs, back to the first."""
    if not oids:
        return ""
    full_ids(oids, known)
    text = "\n".join(sorted(set(oids)) + ["^" + o for o in sorted(set(known))]) + "\n"
    r = subprocess.run(["git", "-C", repo, "rev-list", "--objects", "--quiet",
                        # what the project's git server gave is there, though this copy may lack the file
                        *(["--exclude-promisor-objects"] if full_copy.partial(repo) else []), "--stdin"], input=text.encode(),
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=STEP_S, creationflags=_NO_WINDOW)
    return "" if r.returncode == 0 else (r.stderr.decode("utf-8", "replace").strip()[-300:] or f"exit {r.returncode}")


def _sha(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for part in iter(lambda: f.read(1 << 20), b""):
            h.update(part)
    return h.hexdigest()


def _read(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(path: str, d: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".new"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, indent=0)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


class Saves:
    """<state>/slot-saves/<slot>: what was saved from this slot, and its index saved.json
    {"files": {checkout: {path: {sha, tar}}}, "commits": {commit: its backup file}, "bundles": {backup
    file: {sha, needs: the older ones it is read after}}}."""

    def __init__(self, state_dir: str, sid: str, stamp: str):
        self.root = os.path.join(state_dir, "slot-saves", re.sub(r"[^A-Za-z0-9._-]", "_", sid))
        self.dir = os.path.join(self.root, stamp)
        self.index = os.path.join(self.root, "saved.json")
        d = _read(self.index)
        self.files = d.get("files") if isinstance(d.get("files"), dict) else {}
        self.commits = d.get("commits") if isinstance(d.get("commits"), dict) else {}
        self.bundles = d.get("bundles") if isinstance(d.get("bundles"), dict) else {}
        self.seen: dict = {}
        self.gaps = d.get("gaps") if isinstance(d.get("gaps"), list) else []      # told once: history that is gone

    def keep(self) -> None:
        _write(self.index, {"files": self.files, "commits": self.commits, "bundles": self.bundles, "gaps": self.gaps})

    def there(self, name: str) -> bool:
        return bool(name) and os.path.isfile(os.path.join(self.root, *name.split("/")))

    def path(self, name: str) -> str:
        return os.path.join(self.root, *str(name).split("/"))

    def reads(self, name: str) -> bool:
        """This backup file and those it needs are here, and as they were written: what counts as
        saved is deleted on the slot. A disk that does not answer now stops the clean-up."""
        for n in self.chain(name):
            if n not in self.seen:
                try:
                    self.seen[n] = _sha(self.path(n)) == (self.bundles.get(n) or {}).get("sha")
                except (FileNotFoundError, NotADirectoryError):
                    self.seen[n] = False
                except OSError as e:
                    raise Stop(f"the backup file {self.path(n)} could not be read: {e}"[:400]) from None
        return all(self.seen[n] for n in self.chain(name))

    def chain(self, name: str) -> list:
        """What is read for this backup file, in this order."""
        return [*(self.bundles.get(name) or {}).get("needs", []), name]

    def saved(self, oids) -> dict:
        """{commit: its backup file} of those that can still be read back."""
        return {o: self.commits[o] for o in oids if o in self.commits and self.reads(self.commits[o])}


def _slug(path: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(path).strip("/")) or "checkout"


def _name_ok(name: str) -> bool:
    """A name in the saved file that is safe wherever somebody unpacks it later."""
    p = name.split("/")
    return (len(p) > 1 and p[0] == "files" and all(x not in ("", ".", "..") for x in p)
            and not re.search(r'[\\:\x00-\x1f]', name))


def _tar(path: str) -> tuple:
    """(manifest rows or None, {path: (size, sha256)}) of what a checkout sent. Ordinary files under
    files/ only, each name once: this file is there to be unpacked by hand one day."""
    rows, got = None, {}
    with tarfile.open(path, "r:", errors="surrogateescape") as tf:
        for m in tf:
            if not m.isreg() or m.issparse():
                raise ValueError(f"{m.name[:100]!r} is not an ordinary file")
            f, h, n = tf.extractfile(m), hashlib.sha256(), 0
            if m.name == "manifest.json" and rows is None:
                if m.size > ANSWER_MAX:
                    raise ValueError("its list of files is too long")
                rows = json.loads(f.read())
                continue
            if not _name_ok(m.name) or m.name[6:] in got:
                raise ValueError(f"{m.name[:100]!r} is no name that can be saved")
            for part in iter(lambda: f.read(1 << 20), b""):
                h.update(part)
                n += len(part)
            got[m.name[6:]] = (n, h.hexdigest())
    return rows, got


def save_files(slot: dict, saves: Saves, everything: dict, checkout: str) -> dict:
    """One checkout's changed and untracked files, saved here and read back. {"rows", "new"}."""
    kept = {p: r for p, r in (saves.files.get(checkout) or {}).items() if saves.there(str(r.get("tar") or ""))}
    os.makedirs(saves.dir, exist_ok=True)
    if T.size_of(saves.root) > SAVES_MAX:
        raise Stop(f"{saves.root} holds more than {SAVES_MAX >> 30} GB saved from this slot: move the whole "
                   "folder to another place (its backup files are read together), and the next clean-up starts a new one")
    tar = os.path.join(saves.dir, _slug(checkout) + ".tar")
    with open(tar, "wb") as f:
        ask(slot, "box", "files", out=f, all=everything, repo=checkout, known={p: r.get("sha") for p, r in kept.items()})
        f.flush()
        os.fsync(f.fileno())
    try:
        rows, got = _tar(tar)
    except (tarfile.TarError, OSError, ValueError, AttributeError) as e:
        raise Stop(f"the copy of {checkout}'s files cannot be read back ({type(e).__name__}: {e})"[:300]) from None
    if rows is None:
        raise Stop(f"the copy of {checkout}'s files broke off")
    sent = {T.tar_name(r["path"])[6:]: (r["size"], r["sha"]) for r in rows if r.get("sent")}
    if sent != got:
        wrong = sorted(set(sent) ^ set(got)) or [p for p in sent if sent[p] != got.get(p)]
        raise Stop(f"the copy of {checkout}'s files is not the same as on the slot: {len(got)} of {len(sent)} came, "
                   f"wrong is {', '.join(wrong[:3])}")
    name = f"{os.path.basename(saves.dir)}/{os.path.basename(tar)}"
    index = {}
    for r in rows:
        if r.get("none"):
            continue
        old = kept.get(r["path"]) or {}
        if not r.get("sent") and old.get("sha") != r["sha"]:
            raise Stop(f"{checkout}: {r['path']} was not copied")
        index[r["path"]] = {"sha": r["sha"], "tar": name if r.get("sent") else old["tar"]}
    if got:
        with open(tar[:-4] + ".txt", "w", encoding="utf-8", errors="surrogateescape", newline="\n") as f:
            f.write("".join(f"{r['state']} {r['path']}\n" for r in rows))
        saves.files[checkout] = index
        saves.keep()
    else:
        os.remove(tar)
    return {"rows": rows, "new": len(got)}


def _take(repo: str, path: str) -> str:
    """Take a pack a slot sent into `repo`: '' or what was wrong with it."""
    with open(path, "rb") as f:
        r = subprocess.run(["git", "-C", repo, "index-pack", "--stdin", "--fix-thin", f"--max-input-size={STREAM_MAX}"],
                           stdin=f, timeout=STEP_S, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, creationflags=_NO_WINDOW)
    os.remove(path)
    return "" if r.returncode == 0 else r.stdout.decode("utf-8", "replace").strip()[-200:] or f"exit {r.returncode}"


def has_itself(slot: dict, everything: dict, repo: str, checkouts: list, oid: str, known: list, work: str) -> None:
    """Before a commit a checkout (the first of these) named is put into the slot's copy: it and the
    others send all of it that the copy lacks. Without that a checkout could ask for a commit it only
    knows the name of."""
    # without the files of what the copy has too: a commit that starts from gone history has all of the game's
    need = {x.split(" ")[0] for x in _git(repo, "rev-list", "--objects", "--stdin",
                                          inp="\n".join([oid] + [f"^{o}{x}" for o in known for x in ("", "^{tree}")]) + "\n").splitlines()}
    count = len(need)
    for checkout in checkouts:
        if not need:
            return
        path, own = os.path.join(work, "own.pack"), tempfile.mkdtemp(prefix="own-", dir=work)
        with open(path, "wb") as f:
            ask(slot, "box", "pack", out=f, all=everything, repo=checkout, ids=sorted(need))
        _git(work, "init", "-q", "--bare", own)
        why = _take(own, path)
        if why:
            raise Stop(f"{checkout} could not send what {oid[:12]} is made of: {why}")
        need -= {x.split(" ")[0] for x in _git(own, "cat-file", "--batch-check=%(objectname)", "--batch-all-objects").splitlines()}
    if need:
        raise Stop(f"{checkouts[0]} is on {oid[:12]}, which the slot's copy lacks, and could not send all of it "
                   f"({len(need)} of {count} objects are missing)")


def end_at(repo: str, oids) -> None:
    """The history in `repo` ends at these commits: what was before them is not here."""
    full_ids(oids)
    had = T.shallow_of(repo)
    if set(oids) - set(had):
        T.write_shallow(repo, sorted({*had, *oids}))


def real_ends(repo: str) -> set:
    """The ends `repo` was told of that are some: a parent is missing. The others are none any more."""
    out = set()
    for oid in T.shallow_of(repo):
        head = _git(repo, "cat-file", "commit", oid, rcs=None).split("\n\n", 1)[0].splitlines()
        up = [x[7:] for x in head if x.startswith("parent ")]
        if set(up) - _has(repo, up):
            out.add(oid)
    if out:
        T.write_shallow(repo, sorted(out))
    elif os.path.exists(os.path.join(repo, "shallow")):
        os.remove(os.path.join(repo, "shallow"))
    return out


def told(bundle: str, start: str) -> list:
    """What the commits.txt beside a backup file says in the lines that start so."""
    try:
        with open(os.path.join(os.path.dirname(bundle), "commits.txt"), encoding="utf-8") as f:
            return [x[len(start):].strip() for x in f if x.startswith(start)]
    except OSError:
        return []


def ends_of(bundle: str) -> list:
    """The commits a backup file starts from without their history."""
    return told(bundle, END)


def read_in(repo: str, path: str, name: str) -> str:
    """A backup file's commits into `repo`: '' or what git said."""
    end_at(repo, ends_of(path))
    r = subprocess.run(["git", "-C", repo, "fetch", "-q", "--no-tags", path, f"+refs/*:refs/{name}/*"], stdin=subprocess.DEVNULL,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=STEP_S, creationflags=_NO_WINDOW,
                       env={**os.environ, "LC_ALL": "C"})
    return "" if r.returncode == 0 else r.stdout.decode("utf-8", "replace").strip()[-300:] or f"exit {r.returncode}"


def bring_back(saves: Saves, repo: str, oids, missing) -> None:
    """The commits an earlier clean-up saved, with those the slot has no more, into `repo` from their
    backup files. `missing`, which no checkout has: when no clean-up saved one, it may be in a backup
    somebody made by hand beside them, or in a folder that was moved away in there. A file that should
    be readable and is not stops the clean-up: nothing is given up for gone because of it."""
    there = saves.saved(oids)
    files = [os.path.normpath(p) for p in dict.fromkeys(saves.path(n) for name in dict.fromkeys(there.values())
                                                        for n in saves.chain(name))]
    for i, path in enumerate(files):
        why = read_in(repo, path, f"found/{i}")
        if why:
            raise Stop(f"the backup file {path} is as it was written, but git could not read it now: {why}")
    if set(missing) - _has(repo, missing):
        others = glob.glob(os.path.join(glob.escape(os.path.dirname(saves.root)), "**", "*.bundle"), recursive=True)
        for i, path in enumerate(sorted({os.path.normpath(p) for p in others} - set(files))):
            why = read_in(repo, path, f"other/{i}")
            if why and "prerequisite" not in why:         # (one that needs a file which is gone is no fault)
                sha = told(path, SHA)
                if not sha or sha[0] == _sha(path):
                    raise Stop(f"the backup file {path} cannot be read, and history that is no longer on the slot may be in "
                               f"it: {why}. Repair it, or move it out of the folder")


def prove(slot: dict, saves: Saves, everything: dict, workspace: str, tips: set, led: set, checkouts: list, work: str,
          verified: dict, branch: str = "") -> dict:
    """Every commit of `tips` (`led`: those a branch or a checkout is on) is here with all its history,
    in the main branch or in a backup file (a sprint's branch may go one day). {"repo": the repository
    beside the project's that has them all, "saved": how many commits went into a new backup file,
    "gaps": how many start from history that is nowhere any more, when that is new}."""
    repo = beside(workspace, os.path.join(work, "proof.git"))
    ours = _has(repo, _git(workspace, "for-each-ref", "--format=%(objectname)", "refs/heads", "refs/tags").split())
    main = _git(workspace, "rev-parse", "-q", "--verify", f"refs/heads/{branch}^{{commit}}", rcs=None).strip()
    past = [main] if main else sorted(ours)
    away = sorted(set(tips) - _has(repo, tips))
    # what each checkout has of the history before them: one may have more of it than another
    parents, ends, has = {}, set(), {}
    stop = _git(repo, "rev-list", "--stdin", inp="\n".join(past) + "\n").split() if away else []
    for checkout in checkouts if away else []:
        said = ask(slot, "box", "walk", all=everything, repo=checkout, oids=away, stop=stop)
        full_ids(said["parents"], said["ends"], *said["parents"].values())
        has[checkout] = set(said["parents"])
        parents.update(said["parents"])
        ends |= set(said["ends"])
    up = {p for ps in parents.values() for p in ps}
    known = _has(repo, up | set(parents))
    if (up | set(parents)) - known:
        bring_back(saves, repo, (up | set(parents)) - known, up - known - set(parents))
        known = _has(repo, up | set(parents))
    for checkout, mine in has.items():
        want = sorted(mine - known)
        if want:
            _fetch(slot, everything, checkout, repo, want, sorted(known), work)
            known |= _has(repo, want)
    lost = sorted((set(away) | set(parents)) - _has(repo, set(away) | set(parents)))
    if lost:
        raise Stop(f"{len(lost)} commit(s) that are only on the slot did not arrive here, the first is {lost[0][:12]}")
    # A commit whose parent is nowhere: cut off long ago and its backup file is gone, or somebody fetched
    # only the newest commits. Nothing can bring that back, and all that is still there is saved. But when
    # git on the slot does not know it as an end, that copy is damaged.
    starts = {o for o, ps in parents.items() if set(ps) - known}
    ends |= set(T.shallow_of(repo))
    inside, todo = set(), [o for o in led if o in parents]
    while todo:
        o = todo.pop()
        if o not in inside:
            inside.add(o)
            todo += [p for p in parents[o] if p in parents and o not in ends]
    odd = sorted(starts & inside - ends)
    if odd:
        raise Stop(f"{odd[0][:12]} on the slot starts from a commit that is neither on the slot nor on this machine, "
                   "and no clean-up cut it off there: the slot's copy is damaged")
    end_at(repo, starts)
    gaps = real_ends(repo)
    tips = set(tips) | set(parents)
    old = [o for o in verified.get("commits") or [] if o in ours]
    why = _whole(repo, tips, old)
    if why:
        raise Stop(f"this machine does not have the whole history of what is on the slot: {why}")
    loose = _git(repo, "rev-list", "--stdin", inp="\n".join(sorted(tips) + ["^" + o for o in past]) + "\n").split()
    had = saves.saved(loose)
    new = [o for o in loose if o not in had]
    if new:
        _backup(saves, repo, workspace, past, loose, had, sorted(gaps & set(loose)), old, work)
    fresh = gaps & set(loose) - set(saves.gaps)
    if fresh:
        saves.gaps = sorted({*saves.gaps, *fresh})
        saves.keep()
    # what was walked back to the first commit just now need not be walked again tomorrow
    verified["commits"] = sorted(set(old) | (set(tips) & ours))[-400:]
    return {"repo": repo, "saved": len(new), "gaps": len(fresh)}


def _fetch(slot: dict, everything: dict, checkout: str, repo: str, want: list, known: list, work: str) -> None:
    """The commits `want` of a checkout, with their files, into `repo`. The checkout names all they are
    made of and sends only what is not here: a commit whose parent it has no more would otherwise come
    with every file of the game."""
    path = os.path.join(work, f"{_slug(checkout)}.list")
    with open(path, "wb") as f:
        ask(slot, "box", "list", out=f, all=everything, repo=checkout, want=want, stop=known, known=known)
    if os.path.getsize(path) > LIST_MAX:
        raise Stop(f"{checkout} names more files than there is room for")
    with open(path, encoding="ascii", errors="replace") as f:
        ids = list(dict.fromkeys(f.read().split()))
    os.remove(path)
    full_ids(ids)
    said = _git(repo, "cat-file", "--batch-check=%(objectname)", inp="".join(o + "\n" for o in ids)).splitlines()
    ids = [x.split()[0] for x in said if x.endswith(" missing")]
    if not ids:
        return
    path = os.path.join(work, f"{_slug(checkout)}.pack")
    with open(path, "wb") as f:
        ask(slot, "box", "pack", out=f, all=everything, repo=checkout, ids=ids)
    why = _take(repo, path)
    if why:
        raise Stop(f"the commits only {checkout} has did not arrive whole: {why}")


def _backup(saves: Saves, repo: str, workspace: str, past: list, loose: list, had: dict, gaps: list, known: list, work: str) -> None:
    """The `loose` commits (those `past`, the main branch, does not hold) in one file (a git bundle),
    read back before it counts. What older backup files have (`had`) is not written again: those files
    it is read after are named in the index and in commits.txt."""
    os.makedirs(saves.dir, exist_ok=True)
    path, name = os.path.join(saves.dir, "commits.bundle"), f"{os.path.basename(saves.dir)}/commits.bundle"
    needs = list(dict.fromkeys(n for f in sorted(set(had.values())) for n in saves.chain(f)))
    if len(needs) > CHAIN_MAX:
        needs, had = [], {}                                      # all of it in one file again
    inside = [o for o in loose if o not in had]
    # without the files of the newest version too: one that starts from gone history has all of the game's
    not_in = "".join(f"^{o}\n" for o in [*past, *had, *(f"{o}^{{tree}}" for o in past)])
    rows = [x.split() for x in _git(repo, "rev-list", "--no-walk", "--parents", "--stdin", inp="\n".join(inside) + "\n").splitlines()]
    names = {f"refs/saved/{o}": o for o in sorted(set(inside) - {p for r in rows for p in r[1:]})}
    _git(repo, "update-ref", "--stdin", inp="".join(f"update {n} {o}\n" for n, o in names.items()))
    full_copy.bring(workspace, repo, [*names, *not_in.split()])         # git would fetch them one by one
    _git(repo, "bundle", "create", "-q", path, "--stdin", inp="\n".join(names) + "\n" + not_in)
    back = beside(workspace, os.path.join(work, "back.git"))
    end_at(back, gaps)
    for i, n in enumerate(needs):
        why = read_in(back, saves.path(n), f"older/{i}")
        if why:
            raise Stop(f"the backup file {saves.path(n)} is as it was written, but git could not read it now: {why}")
    _git(back, "fetch", "-q", path, "refs/saved/*:refs/saved/*")
    got = dict(x.split(" ")[::-1] for x in _git(back, "for-each-ref", "--format=%(objectname) %(refname)", "refs/saved").splitlines())
    why = _whole(back, names.values(), known) or ("" if got == names else "a commit is missing in it")
    if not why and set(inside) - _has(back, inside):
        why = "a commit is missing in it"
    if why:
        raise Stop(f"the backup file of the slot's own commits cannot be read back: {why}")
    with open(path, "rb+") as f:
        os.fsync(f.fileno())
    with open(os.path.join(saves.dir, "commits.txt"), "w", encoding="utf-8", newline="\n") as f:
        f.write(f"{SHA}{_sha(path)}\n"
                + "".join(f"read back after: {n}\n" for n in needs) + "".join(f"{END}{o}\n" for o in gaps if o in inside)
                + "".join(o + "\n" for o in inside))
    saves.bundles[name] = {"sha": _sha(path), "needs": needs}
    saves.commits.update({o: name for o in inside})
    saves.keep()


# ---------------------------------------------------------------- the clean-up

def cut_date(workspace: str, open_sprints: list, days: int, now: float) -> tuple:
    """(the date from which commits stay, the open sprint that holds it back or "")."""
    cut, why = now - days * 86400, ""
    asked = sorted({b for sp in open_sprints for b in bases(sp)})
    said = _git(workspace, "rev-list", "--no-walk", "--ignore-missing", "--timestamp", "--stdin",
                inp="\n".join(asked) + "\n").split() if asked else []
    dates = dict(zip(said[1::2], said[::2]))
    for sp in open_sprints:
        at = [float(sp["start"])] if sp.get("start") else []
        at += [float(dates[b]) for b in bases(sp) if b in dates]
        if at and min(at) - MARGIN_S < cut:
            cut, why = min(at) - MARGIN_S, str(sp["id"])
    return cut, why


def bases(sp: dict) -> list:
    """The commits an open sprint started from: this attempt's, and the first one's."""
    return [str(b) for b in dict.fromkeys(sp.get("bases") or [sp.get("base")]) if re.fullmatch(r"[0-9a-f]{40}", str(b or ""))]


def _same(before: list, after: list, open_ids: list) -> list:
    """The changes a checkout has now and had not before, or the other way round. What the steps
    themselves take away (old evidence, scratch files) is left out."""
    def rows(x):
        return {(s, p) for s, p in x
                if not (p.startswith(T.SCRATCH[0] + "/") or p.startswith(T.SCRATCH[1] + "/")
                        or (p.startswith(T.EVIDENCE + "/") and "D" in s
                            and not T.is_open(p.split("/")[2], open_ids)))}
    return sorted(rows(before) ^ rows(after))


def run(slot: dict, job: dict, box: dict, give_way: Optional[threading.Event] = None) -> None:
    """The whole clean-up of one slot, in a worker thread: commands only, never the store. What
    happened is in `box` ("done" last)."""
    t0 = time.time()
    box.update(step="look", ok=False, started=t0)
    work = tempfile.mkdtemp(prefix="foundry-slot-clean-")
    held: list = []
    try:
        _run(slot, job, box, give_way or threading.Event(), work, held)
        box["ok"] = True
    except Stop as e:
        box.update(why=str(e), busy=e.busy)
        if e.broken:
            settle(slot, job["project"])
    except Exception as e:                                       # noqa: BLE001
        box["why"] = f"{type(e).__name__}: {e}"[:400]
    finally:
        for f in held:
            try:
                f.close()
            except OSError:
                pass
        shutil.rmtree(work, onerror=_force)
        box["seconds"] = int(time.time() - t0)
        box["done"] = time.time()


def settle(slot: dict, project: str) -> None:
    """Wait until nothing of a clean-up runs on the slot any more, then take away what it left half
    made. A step goes on there when the connection breaks or this program ends; no gate may start
    beside it. A slot that does not answer for SILENT_S is given up: no gate runs there either."""
    from . import slotkeep as SK
    bare = SK.bare_path(slot)
    slot = {**slot, "asked_for": {"project": project, "source": bare}}
    begun, heard = time.time(), time.time()
    for side, op in (("box", "still"), ("host", "clear")):
        while time.time() - begun < 2 * STEP_S:
            try:
                ask(slot, side, op, bare=bare, timeout=300)
                break
            except Stop as e:
                if not e.busy and not e.broken:
                    break
                if e.busy:
                    heard = time.time()
                elif time.time() - heard > SILENT_S:
                    break
            time.sleep(AGAIN_S)


def _settled(slot: dict, project: str, box: dict) -> None:
    try:
        settle(slot, project)
    finally:
        box["done"] = time.time()


def _force(func, path, _exc) -> None:
    try:
        os.chmod(path, 0o700)
        func(path)
    except OSError:
        pass


class Lease:
    """The host's lease of the slot, renewed while the clean-up runs (a step can take hours)."""

    def __init__(self, renew):
        self.renew, self.over = renew, threading.Event()
        renew()
        self.thread = threading.Thread(target=self._beat, daemon=True)
        self.thread.start()

    def _beat(self) -> None:
        while not self.over.wait(BEAT_S):
            try:
                self.renew()
            except Exception:                                    # noqa: BLE001 (the next one tries again)
                pass

    def close(self) -> None:
        self.over.set()
        self.thread.join(120)


def _run(slot: dict, job: dict, box: dict, give_way: threading.Event, work: str, held: list) -> None:
    from . import slot_blender as SB
    from . import slotkeep as SK
    sid, ws = str(slot["id"]), job["workspace"]
    bare = SK.bare_path(slot)
    if not bare:
        raise Stop("the slot has no bare copy of the game")
    slot = {**slot, "asked_for": {"project": job["project"], "source": bare}}

    t0 = time.time()

    def step(name: str) -> None:
        if give_way.is_set():
            raise Stop("a sprint needs the slot", busy=True)
        if SB.wanted_since(sid, t0):
            raise Stop("a Blender job waits for the slot", busy=True)
        box["step"] = name

    # nothing of Blender starts there from this machine until the end (slot_blender.choose_worker)
    for _ in range(JOBS):
        got = SB.local_try(JOBS, sid)
        if got is None:
            raise Stop("a Blender job runs there", busy=True)
        held.append(got[1])
    # the lease of this coordinator's last round says "busy" up to 25 minutes on: nothing of it is there
    # any more (the tick holds the slot's lock)
    SK.lease(slot, False, owner=job["owner"])
    # v0.181.300's own check on the host: a gate, a Blender job, Studio's MCP, another one's mark
    if SL.limited(slot):
        rc, said = SK._run(SL.word_argv(slot, "busy"))
    else:
        rc, said = SK._run(SL.host_argv(slot, ["sh", "-c", SL.busy_guard(slot) + "echo SLOT-IDLE"]))
    if rc or "SLOT-IDLE" not in said:
        raise Stop((said.strip().splitlines() or ["the slot's host does not answer"])[-1][:300], busy=rc == SL.BUSY_RC)
    held.append(Lease(lambda: SK.lease(slot, True, f"{job['project']} cleans up {sid}", job["owner"])))

    before = ask(slot, "host", "look", bare=bare, timeout=1800)
    full_ids([o for _, o in before["refs"]], before["loose"], before["broken"])
    box.update(bytes_before=int(before["bytes"]), free_before=int(before["free"]))
    everything = {"repo": str(slot.get("repo") or ""), "store": job.get("store") or ""}
    cos = ask(slot, "box", "look", timeout=1800, **everything)["checkouts"]
    if len(cos) > CHECKOUTS_MAX:
        raise Stop(f"the slot names {len(cos)} checkouts, more than {CHECKOUTS_MAX}")
    for co in cos:
        full_ids([o for _, o in co["on"]], co["there"], co["before"], co["loose"], co["broken"])
    hidden = sorted(set(map(str, before["borrowers"])) - {str(co["path"]) for co in cos})

    step("save")
    saves = Saves(job["state_dir"], sid, job["stamp"])
    was, box["files"] = {}, 0
    for co in cos:
        if co["kind"] == "lanes":
            continue
        got = save_files(slot, saves, everything, co["path"])
        was[co["path"]] = [[r["state"], r["path"]] for r in got["rows"]]
        box["files"] += got["new"]

    step("prove")
    led = {o for co in cos for _, o in co["on"]} | {o for _, o in before["refs"]}
    tips = led | {o for co in cos for o in co["before"] + co["loose"]} | set(before["loose"])
    if not cos and set(tips) - _has(ws, tips):
        raise Stop("the slot's copy has commits this machine lacks, and no checkout to read them with")
    seen_file = os.path.join(job["state_dir"], "slot-saves", "verified.json")
    seen = _read(seen_file)
    seen = seen if seen.get("workspace") == ws and time.time() - float(seen.get("ts") or 0) < 7 * 86400 else {
        "workspace": ws, "ts": time.time()}
    proof = prove(slot, saves, everything, ws, tips, led, [co["path"] for co in cos], work, seen, job["branch"])
    box.update(commits=proof["saved"], gaps=proof["gaps"])
    # nothing leads to these and part of their files was gone before the clean-up began
    broken = {o for x in [before, *cos] for o in x["broken"]}
    box["damaged"] = len(broken - _has(proof["repo"], broken))
    _write(seen_file, seen)
    # what a checkout is on and the bare copy lacks (somebody committed there) goes into the copy
    # now, so that the checkouts can borrow all of it from there
    holds = {}
    for co in cos:
        for i, (_, oid) in enumerate(co["on"]):
            name = f"{T.KEEP}{_slug(os.path.basename(co['path']))}/{i}"
            holds[name] = oid
            if oid not in co["there"]:
                paths = [co["path"]] + [x["path"] for x in cos if x is not co]
                has_itself(slot, everything, proof["repo"], paths, oid, sorted({o for _, o in before["refs"]}), work)
                r = SL.push_game(slot, proof["repo"], oid, name)
                if r.returncode:
                    raise Stop("the commit a checkout is on could not be put into the slot's copy: "
                               + (r.stdout or b"").decode("utf-8", "replace").strip()[-300:])
    on_slot = {o for _, o in before["refs"]}
    for sp in job["open"]:
        for i, base in enumerate(b for b in bases(sp) if b in on_slot):
            holds[f"{T.KEEP}base/{_slug(sp['id'])}" + (f"-{i}" if i else "")] = base

    step("branches")
    drop = [[n, o] for n, o in before["refs"] if finished(n, job)]
    if drop:
        box["branches"] = len(ask(slot, "host", "drop", bare=bare, refs=drop, holds=holds, timeout=1800)["gone"])

    step("evidence")
    ids = [str(sp["id"]) for sp in job["open"]]
    # v0.181.389: only a project that says so ([automation] slot_cleanup_evidence) has finished
    # sprints' evidence left out of the slot's checkouts; for every other one they stay whole
    if job.get("evidence"):
        ask(slot, "box", "sparse", all=everything, open=ids, timeout=1800)
        box["evidence"] = "left out"
    else:
        try:
            got = ask(slot, "box", "sparse", all=everything, open=ids, whole=True, timeout=1800)
            box["evidence"] = "whole again" if got.get("done") else "kept"
        except Stop as e:
            if e.busy or e.broken:
                raise
            # a checkout that could not get its files back (a full disk) must not keep the
            # steps that free disk from running: said, and tried again at the next clean-up
            box["evidence"] = f"not made whole: {e}"[:300]

    step("scratch")
    cut, back = cut_date(ws, job["open"], job["days"], job["now"])
    box.update(cut=cut, held_back=back)
    got = ask(slot, "box", "scratch", all=everything, open=ids, cut=cut)
    box["scratch"] = int(got["files"])

    step("pack")
    if hidden:
        # it reads the copy's old commits, which the cut would take from under it
        got = {"skip": f"{hidden[0][:200]} on the slot's host borrows from the copy and the slot's container does not show it "
                       "(are the slot's lanes switched off?): switch them on, or delete it when nothing in it is needed"}
    else:
        got = ask(slot, "host", "pack", bare=bare, holds=holds, cut=cut, **job.get("limits") or {},
                  stash=[o for co in cos for kind, o in co["on"] if kind == "stash"])
    if got.get("ready"):
        try:
            full_ids(got["shallow"])
            box["step"] = "cut"                 # no giving way any more: the long part is done
            ask(slot, "box", "cut", all=everything, shallow=got["shallow"])
            swap = ask(slot, "host", "swap", bare=bare, by=job["owner"], **job.get("limits") or {})
        except Stop as e:
            if not e.broken:                    # (a broken call is waited for first: settle)
                try:
                    ask(slot, "host", "clear", bare=bare, timeout=1800)
                except Stop:
                    pass
            raise
        box["cut_done"] = True
        if swap.get("lost"):                    # pushed in these moments; the next push sends all of it
            box["lost"] = [str(x)[:120] for x in swap["lost"]][:20]
    else:
        box["cut_skipped"] = "" if got.get("small") else str(got.get("skip") or "?")[:300]

    box["step"] = "check"
    if box.get("cut_done"):
        ask(slot, "host", "check", bare=bare)
    push = SK.keep_fresh(slot, ws, job["branch"])
    if not push.get("ok"):
        raise Stop(f"a push of {job['branch']} afterwards did not work: {push.get('detail') or '?'}")
    now = ask(slot, "box", "check", all=everything)["status"]
    for path, rows in was.items():
        diff = _same(rows, now.get(path) or [], ids)
        if diff:
            raise Stop(f"{path} shows other changes than before: {', '.join(p for _, p in diff[:3])}")
    after = ask(slot, "host", "look", bare=bare, timeout=1800)
    box.update(bytes_after=int(after["bytes"]), free_after=int(after["free"]))


JOBS = 16                               # more Blender jobs than any slot has


def finished(ref: str, job: dict) -> bool:
    """A branch the clean-up removes: a finished sprint's, or a Blender run's of a worktree that is
    gone. A name the coordinator does not know stays."""
    m = re.fullmatch(r"refs/heads/(slot|blender)/(.+)", ref)
    if not m or not T.DROP.fullmatch(ref):
        return False
    return m.group(2) in job["finished"] if m.group(1) == "slot" else m.group(2) not in job["blender"]


# ---------------------------------------------------------------- when it runs

def _on(P) -> bool:
    try:
        return auto_get(P, "slot_cleanup") is True
    except Exception:                                            # noqa: BLE001
        return False


def _key(pid: str, sid: str) -> str:
    return f"slot_clean:{pid}:{sid}"


def record(store, pid: str, sid: str) -> dict:
    """What the last clean-up of this slot did."""
    try:
        d = json.loads(store.meta(_key(pid, sid)) or "{}")
        return d if isinstance(d, dict) else {}
    except ValueError:
        return {}


def opened(c, P) -> list:
    """The open sprints, each with its earliest start and all it started from: a sprint that was reset
    or opened again begins a new attempt, but its gates still compare with the first one's."""
    out = []
    for t in c.store.tasks(P.id):
        if t["state"] not in S.TERMINAL:
            data = t.get("data") or {}
            at = [float(x) for x in (t.get("started_ts"), data.get("queue_ts")) if x]
            out.append({"id": t["task_id"], "start": min(at, default=0),
                        "bases": [b for b in (t.get("base_sha"), data.get("task_base")) if b]})
    return out


def job_for(c, P, sid: str, slot: dict) -> dict:
    """What the worker needs to know from the store."""
    from . import slotkeep as SK
    from .lane_fetch import store_path
    from .slot_blender import run_name
    from .tracks.manager import LIVE_STATES
    rows = c.store.tasks(P.id)
    live = [t for t in c.store.tracks(P.id) if t["state"] in LIVE_STATES]
    now = time.time()
    return {"project": P.id, "workspace": P.profile.workspace, "branch": P.profile.branch,
            "state_dir": c.state_dir, "owner": SK.owner_id(P.id), "now": now,
            "stamp": time.strftime("%Y%m%d-%H%M%S", time.localtime(now)),
            "days": max(1, int(auto_get(P, "slot_history_days"))),
            "evidence": bool(auto_get(P, "slot_cleanup_evidence")),
            "open": opened(c, P),
            "finished": sorted(t["task_id"] for t in rows if t["state"] in S.TERMINAL),
            "blender": sorted({run_name(w) for w in [P.profile.workspace] + [t.get("worktree") or "" for t in live] if w}),
            "store": store_path(slot, P.id)}           # looked for also when the lanes are off now


def refusal(c, P, sid: str, slot: dict, by_hand: bool = False) -> str:
    """Why the slot is not cleaned now ('' = it can be)."""
    from . import slot_pool as SP
    from . import slotkeep as SK
    if not SK._remote(slot) or not SL.game_push_url(slot):
        return "only a slot on another machine has a copy to clean up"
    if slot.get("os") == "windows" and SL.lanes_refusal(slot):
        return SL.lanes_refusal(slot)
    # a slot of another user, or one given to another project, is not this coordinator's to clean
    why = SP.blocked(c.store, P.id, sid, P.profile)
    if why:
        return why
    if SK.upgrading(c, P, sid):
        return "its upgrade runs"
    if not by_hand:
        # v0.181.389: a paused project starts no work of its own, the daily clean-up included
        proj = c.store.project(P.id)
        if proj and proj.get("paused"):
            return "the project is paused"
    if not SK.idle(c, P, sid):
        return "busy (a track or a lock holds it)"
    for other in SL.configured(P.profile):
        if other == sid:
            continue
        if any(l["resource"] == SL.LOCK_PREFIX + other and l["task_id"] in (CLEANER, BY_HAND) for l in c.store.locks()):
            return f"{other} is being cleaned up"
        rec = record(c.store, P.id, other)
        if not by_hand and 0 < int(rec.get("deep") or 0) < HOLDS_BACK:
            return f"the clean-up of {other} failed while its history was cut: the other slots wait until it worked there"
    return ""


def due(c, P, sid: str, now: float) -> bool:
    """Once a day, after a sprint on the slot ended, and soon again when it had to give way."""
    rec = record(c.store, P.id, sid)
    at = float(rec.get("at") or 0)
    if not at:
        first = float(c.store.meta(f"slot_clean_first:{P.id}") or 0)
        return not first or now - first >= FIRST_ALONE_S
    if rec.get("busy"):
        return now - at >= BUSY_AGAIN_S
    if now - at >= EVERY_S:
        return True
    ended = [float(t.get("updated_ts") or 0) for t in c.store.tracks(P.id)
             if str((t.get("data") or {}).get("slot") or "") == sid and t["state"] not in ("planned", "running", "merging")]
    return rec.get("ok") is True and now - at >= AFTER_SPRINT_S and max(ended, default=0) > at


def tick(c, P, sid: str, slot: dict, st: dict, now: float, start=None) -> list:
    """slotkeep.tick's part for one slot: take in a clean-up that ended, start one that is due."""
    out: list = []
    lock = SL.LOCK_PREFIX + sid
    cur = st.get("clean")
    if cur:
        if "done" not in cur["box"]:
            if cur.get("settle"):
                return out
            from .tracks.manager import LIVE_STATES
            if any(str((t.get("data") or {}).get("slot") or "") == sid and t["state"] in LIVE_STATES
                   for t in c.store.tracks(P.id)):
                cur["give_way"].set()
            return out
        c.store.release(P.id, CLEANER, [lock])
        if cur.get("settle"):
            c.store.release(P.id, BY_HAND, [lock])
        else:
            out += collect(c, P, sid, cur["box"], now)
        st.pop("clean", None)
        st["at"] = -1e18                    # the round that follows takes the host's lease away
        return out
    def begin(target, args, **more) -> None:
        st["clean"] = {"box": args[-1] if more else args[2], "give_way": threading.Event() if more else args[3], **more}
        try:
            if start is not None:
                start(target, args)
            else:
                threading.Thread(target=target, args=args, daemon=True, name=f"slotclean-{sid}").start()
        except Exception:
            st.pop("clean", None)
            c.store.release(P.id, CLEANER, [lock])
            raise

    for l in c.store.locks():               # left by a coordinator, or a command, that stopped in the middle
        if l["resource"] == lock and l["project_id"] == P.id and (
                l["task_id"] in (CLEANER, BY_HAND) and not _alive(c, P, sid, l)):
            begin(_settled, (dict(slot), P.id, {}), settle=True)
            return out
    if not _on(P) or st.get("box") is not None:
        return out
    if now - c.__dict__.setdefault("_slot_clean_from", now) < SETTLE_S or now - float(st.get("clean_asked") or -1e18) < 60:
        return out
    st["clean_asked"] = now
    if not due(c, P, sid, now):
        return out
    why = refusal(c, P, sid, slot)
    st["clean_waits"] = why
    if why:
        return out
    args = (dict(slot), job_for(c, P, sid, slot), {}, threading.Event())
    c.store.set_meta(_pid_key(P.id, sid, CLEANER), _me())
    if c.store.acquire([lock], P.id, CLEANER) is None:
        begin(run, args)
    return out


def _pid_key(pid: str, sid: str, holder: str) -> str:
    return f"slot_clean_pid{holder}:{pid}:{sid}"


def _me() -> str:
    """This program: its number, and when it started (a number is used again after a restart)."""
    return f"{os.getpid()} {procjob._create_time(os.getpid()) or 0}"


def _alive(c, P, sid: str, lock: dict) -> bool:
    """The program that took this lock still runs: the service, or the command `slot-keep clean`."""
    from .supervisor import pid_alive
    try:
        pid, began = str(c.store.meta(_pid_key(P.id, sid, lock["task_id"])) or "0 0").split()
        pid, began = int(pid), float(began)
    except ValueError:
        pid = began = 0
    if began and abs((procjob._create_time(pid) or 0) - began) > 2:
        return False
    if pid == os.getpid() and lock["task_id"] == CLEANER:
        return any(th.name == f"slotclean-{sid}" and th.is_alive() for th in threading.enumerate())
    return pid_alive(pid) and time.time() - float(lock["acquired_ts"] or 0) < 12 * STEP_S


def wanted(c, held: Optional[dict]) -> None:
    """Somebody could not take a lock: when a clean-up holds it, that one ends after its step."""
    if held and held.get("task_id") == CLEANER:
        sid = str(held.get("resource") or "")[len(SL.LOCK_PREFIX):]
        cur = (((c.__dict__.get("_slotkeep") or {}).get(held.get("project_id")) or {}).get(sid) or {}).get("clean")
        if cur:
            cur["give_way"].set()


GB = 2 ** 30


def freed(box: dict) -> float:
    return round(max(0, (box.get("free_after") or 0) - (box.get("free_before") or 0)) / GB, 1)


def collect(c, P, sid: str, box: dict, now: float) -> list:
    """The event, the notice and the record of a clean-up that ended."""
    rec = {k: box[k] for k in ("ok", "step", "why", "busy", "seconds", "cut", "held_back", "cut_done", "cut_skipped", "files",
                               "commits", "branches", "scratch", "damaged", "gaps", "lost", "evidence")
           if k in box}
    rec["at"] = now
    if box.get("ok"):
        rec["freed_gb"] = freed(box)
        rec["free_gb"] = round((box.get("free_after") or 0) / GB, 1)
        if not c.store.meta(f"slot_clean_first:{P.id}"):
            c.store.set_meta(f"slot_clean_first:{P.id}", str(now))
    else:
        last = record(c.store, P.id, sid)
        again = bool(box.get("busy") and last.get("busy") and last.get("why") == box.get("why"))
        rec["last_ok"] = last.get("at") if last.get("ok") else last.get("last_ok")
        # only a clean-up that worked takes this away: the next one may stop earlier, or find the slot busy
        rec["deep"] = int(last.get("deep") or 0) + (box.get("step") in DEEP and not box.get("busy"))
    c.store.set_meta(_key(P.id, sid), json.dumps(rec))
    d = {"slot": sid, **rec, "digest": True, "text": f"{sid}: {words(rec, now)}"}
    if box.get("ok"):
        c.store.event(P.id, "", "slot_cleaned", detail=d)
    elif box.get("busy"):
        again or c.store.event(P.id, "", "slot_clean_waits", detail=d)
    else:
        c.store.event(P.id, "", "slot_clean_failed", detail=d)
        deep = box.get("step") in DEEP
        c.store.event(P.id, "", "operator_notice", detail={
            "kind": "slot_clean", "alert_class": "watch", "slot": sid,
            "title": f"{sid}: the clean-up stopped at \"{box.get('step')}\"",
            "text": f"{sid}: the clean-up stopped at the step \"{box.get('step')}\": {box.get('why')}. "
                    + ("Its history was being shortened: "
                       + ("the other slots are not cleaned until this one worked. " if rec["deep"] < HOLDS_BACK
                          else "the other slots are cleaned again, this one still needs a look. ")
                       + "Its next "
                       "gate shows whether it still works; if not, Access → Machines → Check again sets it up anew. "
                       if deep else "Nothing after that step was done and the slot works as before. ")
                    + f"It is tried again in a day, or now with `slot-keep {P.id} clean --slot {sid} --yes`; the switch is "
                      "slot_cleanup."})
    return [d]


def words(rec: dict, now: float) -> str:
    """The status board's text."""
    if not rec:
        return ""
    ago = max(0.0, now - float(rec.get("at") or now)) / 3600
    when = "just now" if ago < 0.1 else f"{ago:.0f} h ago" if ago >= 1 else f"{ago * 60:.0f} min ago"
    if rec.get("ok"):
        text = f"cleaned up {when}, {rec.get('freed_gb') or 0} GB freed"
        if rec.get("cut_done"):
            text += f", history from {time.strftime('%Y-%m-%d', time.localtime(float(rec['cut'])))}"
            text += f" (open sprint {rec['held_back']})" if rec.get("held_back") else ""
        elif rec.get("cut_skipped"):
            text += f"; its history was not shortened: {rec['cut_skipped']}"
        if str(rec.get("evidence") or "").startswith("not made whole"):
            text += f"; its evidence files are {rec['evidence']}"
        if rec.get("damaged"):
            text += f"; {rec['damaged']} commit(s) nothing led to were already damaged there and are not saved"
        if rec.get("gaps"):
            text += (f"; {rec['gaps']} commit(s) there start from history that is no longer on the slot or in the backup "
                     "files here: what is left of it is saved")
        return text
    if rec.get("busy"):
        return f"clean-up put off {when}: {rec.get('why')}"
    return f"clean-up stopped {when} at \"{rec.get('step')}\": {rec.get('why')}"


def view(c, P, sid: str, st: dict, now: float) -> str:
    cur = st.get("clean")
    if cur and "done" not in cur["box"]:
        if cur.get("settle"):
            return "waits until a clean-up from before has ended on it"
        return f"cleaning up now ({cur['box'].get('step') or 'starting'})"
    return words(record(c.store, P.id, sid), now)


def by_hand(c, P, sid: str, slot: dict, say=print) -> int:
    """`slot-keep PROJECT clean --slot ID --yes`: the same clean-up now, step by step on the screen."""
    from . import slotkeep as SK
    why = refusal(c, P, sid, slot, by_hand=True)
    if why:
        say(f"{sid}: not cleaned up: {why}")
        return 1
    lock, job = SL.LOCK_PREFIX + sid, job_for(c, P, sid, slot)
    c.store.set_meta(_pid_key(P.id, sid, BY_HAND), _me())
    if c.store.acquire([lock], P.id, BY_HAND):
        say(f"{sid}: not cleaned up: something holds it")
        return 1
    box: dict = {}
    th = threading.Thread(target=run, args=(slot, job, box, None), daemon=True)
    try:
        th.start()
        last = ""
        while th.is_alive():
            if box.get("step") and box["step"] != last:
                last = box["step"]
                say(f"{sid}: {last} ...")
            th.join(1)
    finally:
        if th.is_alive():                   # Ctrl-C: the step goes on there, and nothing may start beside it
            say(f"{sid}: stopped here, but a step may still run on the slot. It stays held until the coordinator has "
                "seen that nothing runs there any more.")
        else:
            c.store.release(P.id, BY_HAND, [lock])
            SK.lease(slot, False, owner=SK.owner_id(P.id))
    collect(c, P, sid, box, c.clock())
    say(f"{sid}: {words(record(c.store, P.id, sid), c.clock())}"
        + (f"; {box.get('files') or 0} changed file(s) and {box.get('commits') or 0} commit(s) saved, "
           f"{box.get('branches') or 0} branch(es) and {box.get('scratch') or 0} scratch file(s) removed" if box.get("ok") else ""))
    return 0 if box.get("ok") else 1
