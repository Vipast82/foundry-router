"""v0.181.433: the main checkout and the tracks beside it: a track's landing on main that is whole or not there.

Before main moves to a track's commit, the track's record says so ("landing": from which commit to which). git moves
the files one by one: a program that holds one open, or a coordinator that ends just then, leaves a part of them. Such
a landing is taken back first, in the same quiet moment a landing waits for, and is then tried again. While it is on
record no main session, walk or repo change starts and no other merge looks at the folder (merge.checks_busy, half).
Nothing is touched while the git of that landing may still be at work (_still).

A file that git ignores and the track brings is never written over, unless it has the very same bytes: that merge, and
no other work, waits until it is moved.

v0.181.434: what both kinds of project need stands here once (the record, what is put back, the lock file, the main
sprint's turn). How a landing starts and what is said about it is land, settle_landing and tick here for a game, and
the ones in plain.py for a project that is not a game.
"""
from __future__ import annotations

import os
import re
import subprocess

from ..adapters.git import GitError

LAND_AGAIN_S = 60                    # after a landing that was taken back
STILL_S = 20                         # so long without git's lock file: the git that landed has ended
LATE_S = 900                         # a record that cannot be settled for so long is told to the owner


def line(c, P, res: str) -> dict:
    """The main checkout's sprint does not stand behind one of a track for the local model: the track's gives
    way to it (engine._acquire), and two that let each other go first would both wait for ever."""
    if res != "gpu" or c.tracks.is_track(P):
        return {}
    return {"skip": lambda tid: _on_a_track(c, P, tid)}


def _on_a_track(c, P, tid: str) -> bool:
    from .manager import LIVE_STATES
    row = c.store.track(P.id, c.store.task_track(P.id, tid) or "")
    return bool(row and row["state"] in LIVE_STATES)


def _run(cwd: str, *args, data: str = "", timeout: int = 600) -> subprocess.CompletedProcess:
    from ..adapters.git import git_env, hooks_env
    import foundry_platform as _plat
    env = git_env(None, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never", **hooks_env(cwd))
    r = subprocess.run(["git", "-C", cwd, *args], input=data.encode("utf-8", "surrogateescape"), env=env,
                       capture_output=True, timeout=timeout, creationflags=_plat.NO_WINDOW)
    r.stdout, r.stderr = (x.decode("utf-8", "surrogateescape") for x in (r.stdout, r.stderr))
    return r


class NoAnswer(RuntimeError):
    """git could not say what there is: nothing is taken as done."""


def _changes(ws: str, a: str, b: str) -> list:
    """[(path, blob in a, blob in b)], "" where the commit does not have it. Without submodules: git leaves their
    folders as they are when it goes from one commit to another. Raises NoAnswer."""
    r = _run(ws, "diff", "--raw", "--no-abbrev", "--no-renames", "-z", a, b, "--")
    if r.returncode != 0:
        raise NoAnswer(f"git cannot compare {a[:12]} and {b[:12]}: "
                       f"{' '.join(r.stderr.split())[:200] or f'it ended with {r.returncode}'}")
    part = r.stdout.split("\0")
    out = []
    for i in range(0, len(part) - 1, 2):
        mode, mode_b, was, now, _ = part[i].split(" ")
        if "160000" not in (mode[1:], mode_b):
            out.append((part[i + 1], was.strip("0") and was, now.strip("0") and now))
    return out


def _blobs(ws: str, paths: list, *how) -> dict:
    """{path: the blob its file would be now}, "" for a file that is not there, "?" for what is no file or
    cannot be read now."""
    out, files = {}, []
    for p in paths:
        full = os.path.join(ws, *p.split("/"))
        if os.path.islink(full):
            out[p] = _run(ws, "hash-object", "--stdin", data=os.readlink(full)).stdout.strip() or "?"
        elif os.path.isfile(full) and "\n" in p:
            out[p] = _run(ws, "hash-object", *how, "--", p).stdout.strip() or "?"
        elif os.path.isfile(full):
            files.append(p)
        else:
            out[p] = "" if not os.path.lexists(full) else "?"
    if files:
        got = _run(ws, "hash-object", *how, "--stdin-paths", data="".join(f"{p}\n" for p in files)).stdout.split()
        if len(got) != len(files):                # one of them cannot be read now: each by itself
            got = [(_run(ws, "hash-object", *how, "--stdin-paths", data=p + "\n").stdout.strip() or "?")
                   for p in files]
        out.update(zip(files, got))
    return out


def put_back(P, landing: dict) -> str:
    """Main's folder after a landing that stopped half way: the paths of the track that hold exactly the
    track's content get the one they had; one that it brought goes. Anything else is not touched.
    "" = the folder is right (or main has the track), else what could not be put back. Files that are neither
    main's nor the track's now are named in landing["odd"]. Raises NoAnswer."""
    ws, base, tip = P.profile.workspace, landing["base"], landing["tip"]
    for step in (("symbolic-ref", "HEAD", f"refs/heads/{P.profile.branch}"), ("reset", "-q")) if landing.get("on") else ():
        r = _run(ws, *step)                       # whole(): on main again, with main's list of files
        if r.returncode != 0:
            return f"git's list of files ({' '.join(r.stderr.split())[:300]})"
    if P.ws.is_ancestor(tip, "HEAD"):
        return ""
    busy = _lock(ws)
    if busy:
        return f"git is at work there, or left its lock file {busy}"
    there, rows = set(landing.get("there") or []), _changes(ws, base, tip)
    was = {p: _stat(ws, p) for p, _, _ in rows}
    now = _blobs(ws, [p for p, _, _ in rows])
    have = {p: w or "" for p, _, w in _changes(ws, tip, "HEAD")}
    # a text file that is committed with the line ends it has on disk is known by its bytes
    want = {p: (new, have.get(p)) for p, _, new in rows}
    other = [p for p in want if now[p] not in ("", "?", *want[p])]
    now.update({p: b for p, b in _blobs(ws, other, "--no-filters").items() if b in want[p]})
    back, gone, left, odd = [], [], [], []
    for path, _was, new in rows:
        if path in there or path not in have:
            continue                              # it stood there before, or it was committed since
        if now[path] == new:
            (back if have[path] else gone).append(path)
        elif now[path] == "?" and os.path.isfile(os.path.join(ws, *path.split("/"))):
            left.append(f"{path} (it cannot be read now)")
        elif now[path] != have[path]:
            odd.append(path)
    lit = ("--literal-pathspecs",)
    if gone:                                      # git's list first: it says when another git is at work
        r = _run(ws, *lit, "rm", "-q", "--cached", "--ignore-unmatch", "--pathspec-from-file=-",
                 "--pathspec-file-nul", data="\0".join(gone))
        if r.returncode != 0:
            return f"git's list of files ({' '.join(r.stderr.split())[:300]})"
    moved = 0                                     # each file is looked at again just before: an edit made since stays
    for p in gone:                                # these first: a folder can stand where one of them is
        full = os.path.join(ws, *p.split("/"))
        if _stat(ws, p) != was[p]:
            odd.append(p)
            continue
        try:
            os.remove(full)
            moved += 1
        except OSError as e:
            left.append(f"{p} ({e.strerror or type(e).__name__})")
    for d in landing.get("dirs") or []:           # folders that were not there before, when they are empty
        for here, _, _ in os.walk(os.path.join(ws, *d.split("/")), topdown=False):
            try:
                os.rmdir(here)
            except OSError:
                pass
    for at in range(0, len(back), 50):
        part = [p for p in back[at:at + 50] if _stat(ws, p) == was[p] and _stands(ws, p) in ("", p)]
        odd += [p for p in back[at:at + 50] if p not in part]
        moved += len(part)
        if part and _run(ws, *lit, "checkout", "-q", "HEAD", "--pathspec-from-file=-", "--pathspec-file-nul",
                         data="\0".join(part)).returncode != 0:
            for p in part:
                r = _run(ws, *lit, "checkout", "-q", "HEAD", "--", p)
                if r.returncode != 0:
                    left.append(f"{p} ({' '.join(r.stderr.split())[:300]})")
    landing["odd"], landing["moved"] = odd, moved
    _run(ws, "update-index", "-q", "--refresh")
    return ", ".join(left[:4])


def _stat(ws: str, path: str):
    """What tells that a file was written since (None = it is not there)."""
    try:
        s = os.lstat(os.path.join(ws, *path.split("/")))
    except OSError:
        return None
    return s.st_mtime_ns, s.st_size, s.st_mode


def _lock(ws: str) -> str:
    """git's lock file while it is there: git holds it for as long as it writes files ("" = it is not)."""
    p = _run(ws, "rev-parse", "--git-path", "index.lock").stdout.strip()
    full = os.path.normpath(os.path.join(ws, p or ".git/index.lock"))
    return full if os.path.exists(full) else ""


def _still(mm, P, row: dict, rec: dict) -> bool:
    """The git of this landing has ended. A coordinator that is stopped leaves it at work: then nothing is touched
    until main has the track, or git's lock file is gone for a while."""
    ws = P.profile.workspace
    if rec.get("ended") or P.ws.is_ancestor(rec["tip"], "HEAD"):
        return True
    seen = None if _lock(ws) else float(rec.get("still") or mm.clock())
    if seen != rec.get("still"):
        rec["still"] = seen
        mm._set(P, row, landing=dict(rec))
    return seen is not None and mm.clock() - seen >= STILL_S


def _tops(ws: str, paths: list) -> list:
    """The outermost folders that making these files makes."""
    out = set()
    for p in paths:
        parts = p.split("/")[:-1]
        for i in range(1, len(parts) + 1):
            if not os.path.lexists(os.path.join(ws, *parts[:i])):
                out.add("/".join(parts[:i]))
                break
    return sorted(out)


def settle_landing(mm, P, row: dict) -> bool:
    """A landing on record is finished or taken back. False = the main checkout is not right yet."""
    rec = (row.get("data") or {}).get("landing")
    if not rec:
        return True
    ws, name = P.profile.workspace, row["name"]
    try:
        if not _still(mm, P, row, rec):
            busy = _lock(ws)
            blocked(mm, P, row, f"the landing stopped half way and git may still be at work in {ws}"
                                f"{f' (its lock file {busy})' if busy else ''}", _lock_advice(ws, busy))
            return False
        left = put_back(P, rec)
    except (NoAnswer, GitError, OSError, subprocess.SubprocessError) as e:
        left = " ".join(str(e).split())[:300]
    if left and _gone(mm, P, rec["tip"]):         # git has lost that commit, and main's files show no change
        left = ""
    if left:
        lost = _run(ws, "cat-file", "-e", f"{rec['tip']}^{{commit}}").returncode != 0
        blocked(mm, P, row, f"a part of the track's work may stand in {ws} and cannot be taken back yet: {left}",
                _lock_advice(ws, left) or (
                    "git does not have the track's commit any more, so the files cannot be told apart. Look at "
                    "`git status` there and bring back what you did not change with `git checkout -- <file>`; this "
                    "ends by itself once no file of git's shows a change" if lost
                    else "Close the program that uses it"))
        return False
    odd, kv = rec.get("odd") or [], {"landing": None}
    mm.store.set_meta(f"owner_notice:{P.id}:track:{name}:landing", "")
    if rec.get("moved") or odd:
        kv.update(land_again=mm.clock() + LAND_AGAIN_S, ff_names=[])     # its turn at the next gap
        if (row.get("data") or {}).get("merge_stage") == "ff":       # the next try waits for a quiet main
            kv["ff_blocked"] = (row.get("data") or {}).get("ff_blocked") or mm.clock()
        mm.store.event(P.id, "", "track_landing_settled", detail={
            "track": name, "tip": rec["tip"][:12], "files": rec.get("moved") or 0,
            **({"not_known": odd[:20]} if odd else {})})
    mm._set(P, row, **kv)
    if odd:
        said = [p if _stands(ws, p) else f"{p} (it is missing)" for p in odd[:4]]
        what = ", ".join(said) + (f" and {len(odd) - 4} more" if len(odd) > 4 else "")
        mm.c._owner_notice(P, f"track:{name}", "landing_left", f"{rec['tip'][:12]} {what}",
                           f"{P.id}: look at {len(odd)} file{'s' if len(odd) > 1 else ''} in the main checkout",
                           f"The landing of track {name} stopped half way and was taken back. These files in {ws} are "
                           f"neither as on {P.profile.branch} nor as on the track, so they were not touched: {what}. "
                           "If you did not change them, `git checkout -- <file>` brings them back. The merge goes on "
                           "by itself after that.")
    return True


def _gone(mm, P, tip: str) -> bool:
    ws = P.profile.workspace
    return _run(ws, "cat-file", "-e", f"{tip}^{{commit}}").returncode != 0 and not _lock(ws) and not mm._main_dirty(P)


def _quiet(mm, P, name: str) -> tuple:
    """(nothing of a main sprint or a walk is at work in the main checkout, else why). A main sprint that this very
    record refused its start (engine._acquire), or that lets a merge go first before its next session
    (engine._landing_drain), is not at work: it waits for the record, and the record not for it."""
    from ..prep_queue import _session_busy
    quiet, why = mm.tm.main_quiescent(P)
    if quiet or P.id in getattr(mm.c, "_walks", {}):
        return quiet, why
    for t in mm.tm.main_tasks(P):
        note = str(t.get("next_action") or "")
        waits = note.startswith(f"waiting for the merge gate of track {name} ") or note.endswith("(landing drain)")
        if t["state"] in mm.tm.QUIET_BLOCKERS and (
                not waits or (t.get("session_id") and _session_busy(mm.c, P, t, t["session_id"]))):
            return False, why
    return True, ""


def moved(mm, P) -> None:
    """A merge that waited for files in its way: once none of them stands there any more it has its turn at the next
    gap between main sprints (engine._landing_drain). One that git could not make, with no file known to stand there:
    once main has moved on, because it starts from the new main then."""
    from . import candidate as CD
    for row in mm.store.tracks(P.id):
        d = row.get("data") or {}
        if row["state"] == "merging" and d.get("ff_blocked") and d.get("ff_names") is None and not d.get("landing"):
            cand = CD.of(row)
            if cand and not CD.using(row) and CD._main(P) != cand["base"]:
                CD.again(mm, P, row)
            elif not cand and d.get("merge_stage") == "ff" and not P.ws.is_ancestor(
                    f"refs/heads/{P.profile.branch}", f"refs/heads/{row['branch']}"):
                mm._set(P, row, merge_stage="wait", ff_names=[])
        elif row["state"] == "merging" and d.get("ff_names") and not any(
                _stands(P.profile.workspace, p) for p in d["ff_names"]):
            # main is moved to the track (stage ff) from the start again: that looks for a quiet main first
            mm._set(P, row, ff_blocked=None, ff_names=[], **({"merge_stage": "wait"} if d.get("merge_stage") == "ff" else {}))


def tick(mm, P) -> None:
    """Every record is made good, also of a track that was stopped meanwhile, when the main checkout is quiet."""
    for row in mm.store.tracks(P.id):
        if (row.get("data") or {}).get("landing"):
            try:
                quiet, why = _quiet(mm, P, row["name"])
                if quiet and settle_landing(mm, P, row):
                    for r in mm.store.tracks(P.id):       # how long these wait for main counts from now
                        if r["name"] == row["name"] or \
                                (r.get("data") or {}).get("merge_wait") == _FIRST.format(row["name"]):
                            mm._set(P, r, merge_wait=None)
                elif not quiet:
                    blocked(mm, P, row, why, f"A part of the track's work may stand in {P.profile.workspace}, and it is "
                                             "taken back when that ends")
            except Exception as e:                                # noqa: BLE001 (this one again next time)
                mm.c.log(f"{P.id}: the landing of track {row['name']}: {type(e).__name__}: {e}")


_FIRST = "the landing of track {} is made good first"


def on_record(store, P) -> str:
    """The track whose landing is not made good yet ("" = none)."""
    return next((r["name"] for r in store.tracks(P.id) if (r.get("data") or {}).get("landing")), "")


def half(mm, P, row: dict) -> bool:
    """A landing is on record that is not made good yet: no merge looks at main's folder meanwhile. Why it
    waits is said by settle_landing, on its own track."""
    at = on_record(mm.store, P)
    if at and at != row["name"]:
        mm._wait(P, row, _FIRST.format(at))
    return bool(at)


def _lock_advice(ws: str, text: str) -> str:
    """What to do when git's own lock file is in the way ("" = it is not)."""
    if "index.lock" not in text:
        return ""
    p = _run(ws, "rev-parse", "--git-path", "index.lock").stdout.strip()
    return f"If no git program runs, delete {os.path.normpath(os.path.join(ws, p or '.git/index.lock'))}"


_BEFORE = re.compile(r"would be (?:overwritten|removed)|would lose untracked files|not possible to fast-forward|"
                     r"diverging branches", re.I)           # git says these before it writes a file


def land(mm, P, row: dict, base: str, tip: str, what: str, git):
    """main and its checkout go from `base` to `what`, whose commit is `tip` ("" = nothing is known to land),
    by `git` (manager._git as the caller has it).
    git's answer, or None: not yet, the track says why, and the checkout is as it was or on record."""
    ws = P.profile.workspace

    def go(*flag):
        return git(ws, "merge", "--ff-only", *flag, what, check=False)
    if not tip:
        return go(KEEP)
    if mm.clock() < float((row.get("data") or {}).get("land_again") or 0):
        return None
    try:
        brings = [p for p, was, _ in _changes(ws, base, tip) if not was]
    except NoAnswer as e:
        mm._ff_blocked(P, row, str(e))
        return None
    rec = {"base": base, "tip": tip, "ts": mm.clock(), "dirs": _tops(ws, brings),
           "there": [p for p in brings if os.path.lexists(os.path.join(ws, *p.split("/")))]}
    mm._set(P, row, landing=rec)
    r, mine = keeping(P, base, tip, go)
    if r.returncode == 0 or _BEFORE.search(r.stderr or r.stdout):
        mm._set(P, row, landing=None, land_again=None)
    else:
        mm._set(P, row, landing={**rec, "ended": True})
        if not settle_landing(mm, P, mm.store.track(P.id, row["name"]) or row):
            return None
    if mine:
        in_the_way(mm, P, row, mine)
        return None
    return r


def whole(mm, P, row: dict, main: str, tip: str, said: str, back: bool = False) -> bool:
    """After a checkout that went from main to the candidate `tip` (`back`: from it to main) and ended well: every file
    is there. git leaves a file that a program holds and ends well all the same. Then False: the folder is as on main
    again, or that is on record as for a landing. `said`: git's words."""
    ws, goal = P.profile.workspace, 1 if back else 2
    try:
        seen = {p for _, p in P.ws.status()}
        rows = [r for r in (_changes(ws, main, tip) if seen else []) if r[0] in seen]
        now, raw = (_blobs(ws, [r[0] for r in rows], *how) for how in ((), ("--no-filters",)))
        stay = [r[0] for r in rows if r[goal] not in (now[r[0]], raw[r[0]])]
        if not stay:
            return True
        had = set(_run(ws, "ls-tree", "-r", "-d", "-z", "--name-only", main).stdout.split("\0"))
        brings = [p for p, was, _ in _changes(ws, main, tip) if not was]
    except (NoAnswer, GitError, OSError, subprocess.SubprocessError) as e:
        stay, had, brings, said = [], set(), [], said or " ".join(str(e).split())[:300]
    mm._set(P, row, land_again=mm.clock() + LAND_AGAIN_S, landing={
        "base": main, "tip": tip, "ts": mm.clock(), "ended": True, "there": [], "on": not back,
        "dirs": sorted({p[:i] for p in brings for i, c in enumerate(p) if c == "/"} - had)})
    if settle_landing(mm, P, mm.store.track(P.id, row["name"]) or row) and not back:
        mm._ff_blocked(P, mm.store.track(P.id, row["name"]) or row,
                       said.strip() or f"{', '.join(stay[:4])} stayed as it was; a program may hold it")
    return False


KEEP = "--no-overwrite-ignore"


def keeping(P, base: str, tip: str, go) -> tuple:
    """(git's answer, the ignored files that stand in the way). `go` is the git step, which takes flags. Ignored files
    are not written over, unless every one of them has the very bytes that git would write there."""
    r = go(KEEP)
    mine = [] if r.returncode == 0 else ignored(P, base, tip, r.stderr or r.stdout)
    other = [p for p in mine if not _same(P.profile.workspace, tip, p)]
    if mine and not other:
        return go(), []
    return r, other


def _same(ws: str, tip: str, path: str) -> bool:
    full = os.path.join(ws, *path.split("/"))
    r = _run(ws, "cat-file", "--filters", f"{tip}:{path}")
    if r.returncode != 0 or os.path.islink(full) or not os.path.isfile(full):
        return False
    try:
        with open(full, "rb") as f:
            return f.read() == r.stdout.encode("utf-8", "surrogateescape")
    except OSError:
        return False


def _stands(ws: str, path: str) -> str:
    """What is in the way of making this file: itself, or a file where one of its folders would be ("" = nothing)."""
    parts = path.split("/")
    if os.path.lexists(os.path.join(ws, *parts)):
        return path
    return next(("/".join(parts[:i]) for i in range(1, len(parts))
                 if os.path.isfile(os.path.join(ws, *parts[:i]))), "")


def standing(P, base: str, tip: str, err: str) -> list:
    """What stands where the track brings a file, when git refused because of files in its way."""
    ws = P.profile.workspace
    if not _BEFORE.search(err):
        return []
    try:
        return list(dict.fromkeys(filter(None, (_stands(ws, p) for p, was, _ in _changes(ws, base, tip) if not was))))
    except NoAnswer:
        return []


def ignored(P, base: str, tip: str, err: str) -> list:
    """The files git ignores that the track brings, when git refused because of files in its way."""
    ws, here = P.profile.workspace, standing(P, base, tip, err)
    got = _run(ws, "check-ignore", "-z", "--stdin", data="".join(f"{p}\0" for p in here)).stdout if here else ""
    return [p for p in got.split("\0") if p]


def in_the_way(mm, P, row: dict, mine: list) -> None:
    names = ", ".join(mine[:4]) + (f" and {len(mine) - 4} more" if len(mine) > 4 else "")
    mm._ff_blocked(P, mm.store.track(P.id, row["name"]) or row,
                   f"{names} {'stands' if len(mine) == 1 else 'stand'} there, git ignores it and the track brings it. "
                   "Nothing was touched; the merge goes on by itself once it is moved", mine)


def blocked(mm, P, row: dict, why: str, what: str) -> None:
    """A landing that cannot be made good yet: the track says why, and the owner is told once after a while."""
    row = mm.store.track(P.id, row["name"]) or row
    rec = (row.get("data") or {}).get("landing") or {}
    mm._wait(P, row, why)
    if not rec.get("since"):
        mm._set(P, row, landing={**rec, "since": mm.clock()})
    elif mm.clock() - float(rec["since"]) >= LATE_S:
        mm.c._owner_notice(P, f"track:{row['name']}", "landing", why, f"{P.id}: track {row['name']} cannot merge",
                           f"The landing of track {row['name']} is not made good yet: {why}. {f'{what}. ' if what else ''}"
                           "No main sprint starts meanwhile; the rest goes by itself after that. The track's work is on "
                           f"branch {row.get('branch')}.", told=f"{rec.get('tip')} {rec['since']}")
