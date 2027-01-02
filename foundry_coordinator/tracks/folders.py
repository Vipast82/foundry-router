"""Folders of finished sprints that stayed in `.tracks` (v0.181.414).

A merged track loses its folder by itself (merge._finish). One that was stopped, failed, or whose folder could
not be removed then keeps it, and each is a whole checkout of the game. Once a day a worker thread looks at every
entry of `.tracks` and says why it may go or why it stays; the router's Storage page shows that list. With
`clean_sprint_folders` on (off as delivered) one folder is removed per pass, and only while no merge runs.

A folder goes only when all of this holds, and it is asked again right before it goes:

  - it is this project's track, on this machine, merged or stopped (or failed, and the owner said that its work was
    delivered; one whose red merge was repaired on main becomes merged by itself, settle.py); its sprints are COMPLETE and their work is on main;
  - it is on the track's branch, at the branch's end, and main holds that commit;
  - git sees no changed and no untracked file in it, no merge or rebase is under way, and no file is marked so that git
    would not see a change. An ignored file counts as "git does not hold it" too, except what Foundry writes itself
    (OURS below), and no repository somebody made in there;
  - no link in it leads outside, and all of it could be read;
  - no program uses it.

It is removed with `git worktree remove` without --force, so git refuses once more. The branch stays, and so
does every commit. An EMPTY folder that git does not know is removed too, with a call that takes only an empty one.
Everything else in `.tracks`, and every checkout outside it, is never touched here."""
from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import threading
import time

import foundry_platform as _plat
from foundry_automation.project_kind import is_software
from foundry_automation.project_words import say as project_say

from .. import states as S
from ..automation import get as auto_get

DAY = 86400
SETTLE_S = 1800                    # after a start
NEW_S = 3600
AGAIN_S = 600                      # the next one, while there is one to remove
GIT_S = 900
SHOW = 40
# what Foundry and its tools write into a sprint's folder and git ignores: caches, scratch, the
# session's own settings file, which is a copy
OURS = re.compile(r"(?:.*/)?__pycache__/(?:.*)?|(?:tmp|\.plan/tmp)/(?:.*)?|\.kilo/\.gitignore|"
                  r"(?:kilo\.jsonc|opencode\.jsonc?)(?:\.bak-\d{8}-\d{6})?")
# a project that is not a game (`plain` below): ignored files that a tool makes again, and the copy of
# the agents' settings file that Foundry wrote into the folder
MADE_AGAIN = re.compile(r"(?:.*/)?(?:\.?venv|node_modules|\.pytest_cache|\.mypy_cache|\.ruff_cache|\.tox|\.nox|"
                        r"\.eslintcache|\.eggs|build|dist|[^/]+\.egg-info|htmlcov)(?:/.*)?|(?:.*/)?\.coverage(?:\.[^/]*)?|.*\.py[co]")
SETTINGS = re.compile(r"(?:kilo\.jsonc|opencode\.jsonc?)(?:\.bak-\d{8}-\d{6})?")
VENV_PYTHON = re.compile(r"/\.?venv/bin/python[\d.]*$")
LIVE = ("planned", "running", "merging")
ENDED = ("merged", "stopped")      # a failed one may still be merged again, and that needs its folder
PARTLY = "git removed the checkout, but some of its files are still there: a program held them. Delete them by hand"


class Stay(Exception):
    """Why a folder stays."""


def _git(cwd: str, *args, timeout: float = GIT_S) -> subprocess.CompletedProcess:
    from ..adapters.git import git_env
    env = git_env(None, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never", GIT_OPTIONAL_LOCKS="0")
    return subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, env=env, encoding="utf-8",
                          errors="surrogateescape", timeout=timeout, stdin=subprocess.DEVNULL,
                          creationflags=_plat.NO_WINDOW)


def _ask(cwd: str, *args) -> str:
    r = _git(cwd, *args)
    if r.returncode != 0:
        raise Stay(f"git {args[0]} did not answer: {(r.stderr or r.stdout).strip()[:160]}")
    return r.stdout


def _norm(p: str) -> str:
    return os.path.normcase(os.path.realpath(p))


def is_link(path: str) -> bool:
    st = os.lstat(path)
    return stat.S_ISLNK(st.st_mode) or getattr(st, "st_reparse_tag", 0) == getattr(
        stat, "IO_REPARSE_TAG_MOUNT_POINT", -1)


def _long(p: str) -> str:
    if not _plat.is_windows() or p.startswith("\\\\?\\"):
        return p
    p = os.path.abspath(p)
    return "\\\\?\\UNC" + p[1:] if p.startswith("\\\\") else "\\\\?\\" + p


def walk(path: str, plain: bool = False) -> int:
    """Its size. Raises Stay for a link that leads outside, for a repository in it (git names an ignored folder
    without a look inside), and for anything that could not be read."""
    top, total, n = _norm(path), 0, 0
    todo = [_long(path)]
    while todo:
        here = todo.pop()
        try:
            with os.scandir(here) as it:
                inside = list(it)
            names = {e.name for e in inside}
            if len(todo) + n and (".git" in names or {"HEAD", "objects", "refs"} <= names):
                raise Stay(f"somebody made a repository in it: {os.path.relpath(here, _long(path))[:80]}")
            for e in inside:
                n += 1
                if n % 200 == 0:
                    time.sleep(0.01)
                st = os.lstat(e.path)
                if is_link(e.path):
                    to = _norm(e.path)
                    if plain and VENV_PYTHON.search(e.path.replace(os.sep, "/")):
                        continue           # a Python environment's own link to the Python it was made from
                    if to != top and not to.startswith(top + os.sep):
                        raise Stay(f"{e.name[:60]} in it is a link that leads outside")
                elif stat.S_ISDIR(st.st_mode):
                    todo.append(e.path)
                else:
                    total += st.st_size
        except OSError as x:
            raise Stay(f"a part of it could not be read: {type(x).__name__}") from None
    return total


def in_use(path: str) -> str:
    """'' when no program uses the folder, else which one, or why that is not known."""
    if _plat.is_windows():
        # a folder's own name, given to it again: Windows refuses that while any program has a file or a
        # folder in it open or works in it, and changes nothing
        try:
            os.rename(path, path)
        except OSError:
            return "a program uses it"
    try:
        import psutil
    except ImportError:
        return "" if _plat.is_windows() else "psutil is not installed, so it is not known whether a program uses it"
    top = _norm(path)

    def inside(p) -> bool:
        p = os.path.normcase(str(p or ""))
        return p == top or p.startswith(top + os.sep)
    for p in psutil.process_iter(["pid", "name"]):
        try:
            if inside(p.cwd()) or (not _plat.is_windows() and any(inside(f.path) for f in p.open_files())):
                return f"{str(p.info.get('name') or 'a program')[:40]} uses it"
        except (psutil.Error, OSError):
            continue                       # it has ended, or it is another user's
    return ""


def known(workspace: str) -> dict:
    """{folder: {branch, locked}} of every checkout git knows for this game."""
    out: dict = {}
    cur: dict = {}
    for ln in _ask(workspace, "worktree", "list", "--porcelain").splitlines():
        k, _, v = ln.partition(" ")
        if k == "worktree":
            cur = out.setdefault(_norm(v), {"branch": "", "locked": False})
        elif k == "branch":
            cur["branch"] = v
        elif k == "locked":
            cur["locked"] = True
    return out


def judge(job: dict, name: str, trees: dict) -> dict:
    """{name, bytes, at, go, how, why} of one entry of `.tracks`. Reads only."""
    path = os.path.join(job["root"], name)
    row = {"name": name[:80], "bytes": None, "at": None, "go": False, "how": "", "why": ""}
    try:
        row["at"] = os.lstat(path).st_mtime
        if is_link(path):
            raise Stay("it is a link")
        if not os.path.isdir(path):
            raise Stay("it is not a folder")
        t = job["tracks"].get(name)
        if t and t["state"] in LIVE:
            raise Stay(f"its track is {t['state']}")
        tree = trees.get(_norm(path))
        if not os.listdir(path):
            if tree:
                raise Stay("it is empty, but git still names it as a checkout")
            if not 0 <= time.time() - row["at"] < 1e10 or time.time() - row["at"] < NEW_S:
                raise Stay("it is empty and new: a checkout may be on its way there")
            row.update(go=True, how="empty", bytes=0, why="it is empty, and git does not know it")
            return row
        if tree is None:
            raise Stay(PARTLY if name in job["partly"] else job.get("say", str)("git does not know it as a checkout of this game"))
        if t is None:
            raise Stay("no track of this project made it")
        if t["away"]:
            raise Stay("its sprint ran on a slot")
        if _norm(t["worktree"]) != _norm(path):
            raise Stay("its track has another folder")
        if t["why"]:
            raise Stay(t["why"])
        if tree["locked"]:
            raise Stay("git has it locked")
        if tree["branch"] != "refs/heads/" + t["branch"]:
            raise Stay(f"it is not on its track's branch {t['branch']}"[:160])
        ours = _of_git(job["workspace"], path, job["main"], t["branch"], job.get("plain", False))
        row["bytes"] = walk(path, job.get("plain", False))
        used = in_use(path)
        if used:
            raise Stay(used)
        row.update(go=True, how="checkout", why=f"its sprints are complete, {job['main']} holds all of it, and git finds nothing "
                                                "in it that it does not hold" + (f", except Foundry's own {', '.join(ours)}" if ours else ""))
    except Stay as e:
        row["why"] = str(e)[:240]
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        row["why"] = f"it could not be looked at: {type(e).__name__}"
    return row


def _of_git(workspace: str, path: str, main: str, branch: str, plain: bool = False) -> list:
    """Raises Stay, or returns the kinds of Foundry's own ignored files in it."""
    if _norm(_ask(path, "rev-parse", "--show-toplevel").strip()) != _norm(path):
        raise Stay("it is not a checkout of its own")
    head = _ask(path, "rev-parse", "HEAD").strip()
    if head != _ask(workspace, "rev-parse", "--verify", "refs/heads/" + branch).strip():
        raise Stay("it is not at the end of its branch")
    r = _git(workspace, "merge-base", "--is-ancestor", head, "refs/heads/" + main)
    if r.returncode != 0:
        raise Stay(f"{main} does not hold its last commit" if r.returncode == 1 else "git could not compare it with " + main)
    gd = _ask(path, "rev-parse", "--absolute-git-dir").strip()
    for n in ("index.lock", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply", "BISECT_LOG"):
        if os.path.exists(os.path.join(gd, n)):
            raise Stay(f"git is in the middle of something there ({n})")
    if not os.path.exists(os.path.join(gd, "index")):
        raise Stay("its checkout is not whole")
    # a file marked "assume unchanged" or "skip" may be changed without git saying so
    for x in _ask(path, "ls-files", "-v", "-z").split("\0"):
        if x and (x[0].islower() or x[0] == "S") and os.path.lexists(os.path.join(path, x[2:])):
            raise Stay(f"git is told not to look at {x[2:][:80]}")
    for x in _ask(path, "ls-files", "-s", "-z").split("\0"):
        if x.startswith("160000 "):
            raise Stay("it holds a repository inside it")
    rows = [x for x in _ask(path, "status", "--porcelain=v1", "-z", "--ignored=matching",
                            "--untracked-files=all", "--no-renames", "--ignore-submodules=none").split("\0") if x]
    changed = [x for x in rows if x[:2] not in ("??", "!!")]
    if changed:
        raise Stay(f"{len(changed)} changed file(s), for example {_shown(changed[0][3:])}")
    new = [x[3:] for x in rows if x[:2] == "??" and not (plain and SETTINGS.fullmatch(x[3:]))]
    if new:
        raise Stay(f"{len(new)} file(s) git does not hold, for example {_shown(new[0])}")
    other = [x[3:] for x in rows if x[:2] == "!!" and not OURS.fullmatch(x[3:])
             and not (plain and MADE_AGAIN.fullmatch(x[3:]))]
    if other:
        raise Stay(f"{len(other)} ignored file(s) or folder(s) that git does not hold, for example {_shown(other[0])}")
    return sorted({"__pycache__" if "__pycache__/" in x[3:] else re.sub(r"\.bak-.*", " copies", x[3:]) for x in rows})[:6]


def _settings_away(path: str) -> None:
    for x in _ask(path, "ls-files", "-o", "-z").split("\0"):
        if SETTINGS.fullmatch(x):
            os.remove(os.path.join(path, x))


def _shown(p: str) -> str:
    return p.encode("utf-8", "replace").decode("utf-8")[:100]


def remove(job: dict, row: dict) -> tuple:
    """Asks everything again, then removes that one folder. (how it ended, why): "gone", "stays", or "partly"
    when git took the checkout but could not delete every file."""
    path = os.path.join(job["root"], row["name"])
    try:
        now = judge(job, row["name"], known(job["workspace"]))
        if not now["go"] or now["how"] != row["how"]:
            return "stays", now["why"] or "it is not what it was"
        if now["how"] == "checkout":               # that look took its time: git once more, at the very end
            _of_git(job["workspace"], path, job["main"], job["tracks"][row["name"]]["branch"],
                    job.get("plain", False))
        if not job["may"](row["name"]):
            return "stays", "a merge began, its track runs again, or it was switched off"
        if now["how"] == "empty":
            os.rmdir(path)
            return "gone", ""
    except Stay as e:
        return "stays", str(e)
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        return "stays", f"{type(e).__name__}: {getattr(e, 'strerror', '') or e}"[:200]
    # its ignored files are Foundry's own (judge); git takes them with it, and refuses anything else
    try:
        if job.get("plain"):                       # the agents' settings file is not always ignored there
            _settings_away(path)
        r = _git(job["workspace"], "worktree", "remove", path, timeout=3600)
        why = "" if r.returncode == 0 else (r.stderr or r.stdout).strip()[:200] or f"git ended with {r.returncode}"
    except (Stay, OSError, subprocess.SubprocessError) as e:
        why = f"git did not end by itself: {type(e).__name__}"
    if not os.path.lexists(path):
        return "gone", ""
    try:
        whole = _norm(path) in known(job["workspace"])
    except (Stay, OSError, subprocess.SubprocessError):
        whole = False
    return ("stays", "git did not remove it: " + why) if whole else ("partly", why or "some of its files are still there")


def run(job: dict, box: dict) -> None:
    """In the worker thread. A look: box["rows"]. With job["one"] that folder's removal: box["ended"]."""
    try:
        if job.get("one"):
            box["ended"] = remove(job, job["one"])
            return
        root = job["root"]
        try:
            if is_link(root):
                raise Stay("the .tracks folder is a link to another place; nothing in it is looked at or removed")
            names = sorted(os.listdir(root))[:500]
        except FileNotFoundError:
            names = []
        trees = known(job["workspace"]) if names else {}
        box["rows"] = [judge(job, n, trees) for n in names]
    except Stay as e:
        box["error"] = str(e)
    except Exception as e:                                       # noqa: BLE001
        box["error"] = f"{type(e).__name__}: {e}"[:300]
    finally:
        box["done"] = True


# -- the coordinator's side ---------------------------------------------------------------

def _key(pid: str) -> str:
    return f"track_folders:{pid}"


def record(store, pid: str) -> dict:
    try:
        d = json.loads(store.meta(_key(pid)) or "{}")
        return d if isinstance(d, dict) else {}
    except ValueError:
        return {}


def job_for(c, P, may, one: dict | None = None) -> dict:
    """What the worker needs, read here: it never opens the coordinator's database."""
    from . import settle
    tm, tracks = c.tracks, {}
    for t in c.store.tracks(P.id):
        d = t.get("data") or {}
        why = ""
        tasks = {s: c.store.task(P.id, s) for s in t["sprints"]}
        open_ = [s for s, x in tasks.items() if (x or {}).get("state") != S.COMPLETE]
        if t["state"] not in LIVE:
            if t["state"] not in ENDED and not d.get("delivered"):
                why = settle.waits(c, P, t) if t["state"] == "failed" else f"its track is {t['state']}"
                why = why or "its work is on main; its track ends by itself within minutes"
            elif not tasks or open_:
                why = f"sprint {open_[0]} is not complete" if open_ else "it has no sprint"
            elif d.get("candidate"):
                why = "its merge is still being tested"
            elif not all(tm.delivered(P, x) for x in tasks.values()):
                why = "its work is not on main"
        tracks[t["name"]] = {"state": t["state"], "worktree": t["worktree"] or "", "branch": t["branch"] or "",
                             "away": bool(d.get("host")), "why": why[:240]}
    return {"root": tm.root(P), "workspace": str(P.profile.workspace), "main": P.profile.branch, "tracks": tracks,
            "may": may, "one": one, "partly": record(c.store, P.id).get("partly") or [],
            **({"plain": True, "say": lambda text: project_say(P, text)} if is_software(P) else {})}


def removing(c, pid: str) -> str:
    """The folder that is being removed now ("" = none): its track gets no new merge meanwhile."""
    return ((c.__dict__.get("_track_folders") or {}).get(pid) or {}).get("removing") or ""


def _ended(c, P, rec: dict, how: str, why: str, now: float) -> dict:
    """The end of a removal, for the record and as an event. `rec["removing"]` is its row."""
    r = rec.pop("removing")
    name, size = r["name"], r.get("bytes") or 0
    rows = [x for x in rec.get("rows") or [] if x["name"] != name]
    if how == "gone":
        rec["cleaned"] = {"at": now, "n": 1, "bytes": size, "name": name}
        d = {"folder": name, "bytes": size, "why": r["why"],
             "text": f"removed the finished sprint folder {name} ({size / 1e9:.1f} GB): {r['why']}"}
        c.store.event(P.id, "", "track_folder_removed", detail=d)
    elif how == "partly":
        rec["partly"] = sorted({*(rec.get("partly") or []), name})[-50:]
        d = {"folder": name, "why": why, "text": f"git removed the finished sprint folder {name}, but some of its files are still "
             f"there ({why}). Its branch and its commits are whole. Delete the rest by hand."}
        c.store.event(P.id, "", "track_folder_partly_removed", detail=d)
        rows.append({**r, "bytes": None, "go": False, "why": PARTLY})
    else:
        d = {"folder": name, "why": why}
        c.store.event(P.id, "", "track_folder_not_removed", detail=d)
        rows.append({**r, "go": False, "why": "it was not removed: " + why})
    rec["rows"] = rows
    return d


def tick(c, P, start=None) -> list:
    """Take in a look or a removal that ended, start one that is due. Never raises. What is to be removed is
    written down before git starts, so a restart in the middle loses no event."""
    out: list = []
    try:
        if c.tracks.is_track(P):
            return out
        now = c.clock()
        st = c.__dict__.setdefault("_track_folders", {}).setdefault(P.id, {"from": now, "next": now + SETTLE_S, "on": None})
        live = st["live"] = {t["name"]: t["state"] for t in c.store.tracks(P.id) if t["state"] in LIVE}
        merging = st["merging"] = "merging" in live.values()
        on = auto_get(P, "clean_sprint_folders") is True
        was, st["on"] = st["on"], on

        def go(one=None) -> None:
            try:
                job = job_for(c, P, lambda name: st["on"] and not st["merging"] and name not in st["live"], one)
                box = st["box"] = {}
                if start is not None:
                    start(run, (job, box))
                else:
                    threading.Thread(target=run, args=(job, box), daemon=True, name=f"trackfolders-{P.id}").start()
            except Exception:
                st.pop("box", None)                      # it did not begin: another time
                st.pop("removing", None)
                st["next"] = now + AGAIN_S
                raise
        box = st.get("box")
        if box is not None:
            if not box.get("done"):
                return out
            st.pop("box")
            rec, first = record(c.store, P.id), None
            rec["at"], rec["error"] = now, box.get("error", "")
            if st.pop("removing", None) and rec.get("removing"):
                how, why = box.get("ended") or ("stays", box.get("error") or "the look at it did not end")
                rec["error"] = ""
                out.append(_ended(c, P, rec, how, why, now))
                more = how != "stays" and any(r["go"] for r in rec["rows"])
                st["next"] = now + (AGAIN_S if more else DAY)
            else:
                rec["rows"] = box.get("rows", rec.get("rows") or [])[:200]
                st["next"] = now + DAY
                goes = [r for r in rec["rows"] if r["go"] and r["name"] not in live] if on and "rows" in box else []
                if goes and merging:
                    st["next"] = now + AGAIN_S               # (the look is repeated then)
                elif goes:
                    first = min(goes, key=lambda r: (r["how"] != "checkout", r["at"] or 0, r["name"]))
                    rec["removing"], st["removing"] = first, first["name"]
            c.store.set_meta(_key(P.id), json.dumps(rec))
            if first:
                go(first)
            return out
        if on and was is False:
            st["next"] = min(st["next"], now)            # switched on: soon, not tomorrow
        if now < st["next"] or (on and merging):
            return out
        rec = record(c.store, P.id)
        if rec.get("removing"):                          # the coordinator was started again in the middle of one
            name = rec["removing"]["name"]
            left = os.path.lexists(os.path.join(c.tracks.root(P), name))
            if left:                                     # if git had begun, the next look says how it stands
                rec["partly"] = sorted({*(rec.get("partly") or []), name})[-50:]
            out.append(_ended(c, P, rec, "stays" if left else "gone", "the coordinator was started again meanwhile, or it could not begin", now))
            c.store.set_meta(_key(P.id), json.dumps(rec))
        go()
    except Exception as e:                                       # noqa: BLE001
        try:
            c.log(f"{P.id}: the finished sprint folders: {type(e).__name__}: {e}")
        except Exception:                                        # noqa: BLE001
            pass
    return out


def view(store, P) -> dict:
    """For the router's Storage page; {} before the first look."""
    rec = record(store, P.id)
    if not rec:
        return {}
    rows = sorted(rec.get("rows") or [], key=lambda r: (not r.get("go"), -(r.get("bytes") or 0), r.get("name") or ""))
    return {"what": "sprint_folders", "on": auto_get(P, "clean_sprint_folders") is True, "at": rec.get("at"),
            "rows": rows[:SHOW], "more": max(0, len(rows) - SHOW), "error": rec.get("error") or "",
            "cleaned": rec.get("cleaned") or {}}
