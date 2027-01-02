"""Which machine holds the whole history of the game, and is that copy sound (v0.181.379).

A second workstation, and a new slot, take the recent history only (git's partial clone: the commits,
and an old file when somebody opens it). So one machine must hold all of it: the workstation that runs
the project. `view` tells the router, whose Fleet page names it; once a week `tick` has git read every
file of such a copy again (`git fsck`), at the lowest priority and without writing anything. A copy
that was fetched whole later counts as whole once that check found every file.

`carry` is for the temporary repositories Foundry puts beside the project's: they read its objects,
and in a copy that lacks old files they must know the server that has them."""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path

import foundry_platform as _plat
from foundry_automation.project_words import say as project_say

from . import procjob
from .automation import get as auto_get

DAY = 86400
SETTLE_S = 3600.0                  # after a start, before the first check
AGAIN_S = DAY                      # after one that failed
CHECK_S = 12 * 3600
LOOK_S = 600
# git maps whole packs of a big game (one of 42 GB) into memory, which leaves the computer little free
LESS = ["-c", "core.packedGitLimit=512m", "-c", "core.packedGitWindowSize=32m"]
LOW = 0x40 if _plat.is_windows() else 0          # IDLE_PRIORITY_CLASS
_PARTIAL = r"^(remote\..*\.(promisor|partialclonefilter)|extensions\.partialclone)$"
_CARRY = r"^(remote\..*\.(url|promisor|partialclonefilter)|extensions\.partialclone|core\.sshcommand|credential\..*)$"
# what fsck says about how an old commit or tree was written: the object is there and sound
_FORM = re.compile(r"(?:error|warning) in (?:blob|tree|commit|tag) [0-9a-f]{40}: (?!badTree)")
_seen: dict = {}


def _env() -> dict:
    return {**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}


def _git(repo: str, *args, timeout: float = 120) -> subprocess.CompletedProcess:
    kw = dict(_plat.no_window_kw())
    if LOW:
        kw["creationflags"] = kw.get("creationflags", 0) | LOW
    long = args[:1] in (("fsck",), ("rev-list",))
    low = ["nice", "-n", "19"] if not LOW and long else []
    # the long ones end with the coordinator (and one that was left is ended at its next start)
    return (procjob if long else subprocess).run(
        [*low, "git", "-C", str(repo), *(LESS if long else []), *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, timeout=timeout, env=_env(), **kw)


def _config(repo: str, pattern: str) -> list:
    r = _git(repo, "config", "--null", "--get-regexp", pattern)
    rows = [x.partition("\n") for x in (r.stdout or b"").decode("utf-8", "replace").split("\0") if x]
    return [(k, v) for k, _, v in rows] if r.returncode == 0 else []


def partial(repo: str) -> bool:
    """Git leaves files out of this copy and fetches them when they are read."""
    return bool(_config(repo, _PARTIAL))


def carry(repo: str, folder: str) -> bool:
    """The bare repository `folder`, which borrows `repo`'s objects, can fetch what a partial `repo`
    left out, as `repo` itself does."""
    if not partial(repo):
        return False
    for k, v in [("core.repositoryformatversion", "1"), *_config(repo, _CARRY)]:
        r = _git(folder, "config", "--add" if k.startswith("credential.") else "--replace-all", k, v)
        if r.returncode:
            raise ValueError(f"git config {k}: " + (r.stdout or b"").decode("utf-8", "replace").strip()[-200:])
    return True


def bring(repo: str, view: str, revs: list, strict: bool = False) -> int:
    """Fetch the files that `revs` (as for rev-list, seen from `view`, a repository that borrows
    `repo`'s objects or `repo` itself) need and a partial `repo` left out, all at once. Before a push
    to a slot: git must not do so during it, with the slot's ssh key instead of the project's. `strict`:
    ValueError when git cannot follow `revs` (a branch that did not arrive whole)."""
    if not partial(repo):
        return 0
    r = subprocess.run(["git", "-C", view, "rev-list", "--objects", "--missing=print", "--stdin"],
                       input="".join(x + "\n" for x in revs).encode(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       timeout=1800, env=_env(), **_plat.no_window_kw())
    gone = re.findall(rb"(?m)^\?([0-9a-f]{40})", r.stdout)
    if r.returncode and strict:
        raise ValueError("git rev-list: " + r.stderr.decode("utf-8", "replace").strip()[-200:])
    if r.returncode or not gone:
        return 0
    name = next((k.split(".", 1)[1].rsplit(".", 1)[0] for k, _ in _config(repo, _PARTIAL) if k.startswith("remote.")), "origin")
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    r = subprocess.run(["git", "-C", repo, "-c", "fetch.negotiationAlgorithm=noop", "fetch", "-q", name, "--no-tags",
                        "--no-write-fetch-head", "--recurse-submodules=no", "--filter=blob:none", "--stdin"],
                       input=b"\n".join(gone) + b"\n", stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                       timeout=CHECK_S, env=env, **_plat.no_window_kw())
    if r.returncode:
        raise ValueError(f"{len(gone)} files this machine left on the git server could not be fetched: "
                         + r.stdout.decode("utf-8", "replace").strip()[-200:])
    return len(gone)


def whole(repo: str) -> bool | None:
    """True: this copy is set to hold the whole history and every file of it; one that was partial
    before is so once `check` found nothing missing (`view`). None: no repository there."""
    r = _git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if r.returncode:
        return None
    common = Path((r.stdout or b"").decode("utf-8", "replace").strip())
    try:
        if (common / "shallow").stat().st_size:
            return False
    except OSError:
        pass
    return not any(k.endswith(".partialclonefilter") for k, _ in _config(repo, _PARTIAL))


def check(repo: str) -> str:
    """'' when git finds every object of the whole history and reads each one without a fault."""
    if partial(repo):                  # was partial: git itself would not name what is still missing
        r = _git(repo, "rev-list", "--objects", "--all", "--missing=print", timeout=CHECK_S)
        gone = len(re.findall(rb"(?m)^\?", r.stdout or b""))
        if r.returncode or gone:
            return f"{gone} files of the history are not here" if gone else _words(r)
    r = _git(repo, "fsck", "--full", "--no-dangling", "--no-reflogs", "--no-progress", timeout=CHECK_S)
    if r.returncode == 1 and not _lines(r) and _FORM.search((r.stdout or b"").decode("utf-8", "replace")):
        return ""                      # 1: only the form of objects; a missing or damaged one has a line of its own
    return "" if r.returncode == 0 else _words(r)


def _lines(r) -> list:
    return [x.strip() for x in (r.stdout or b"").decode("utf-8", "replace").splitlines()
            if x.strip() and not x.startswith(("warning", "notice")) and not _FORM.match(x)]


def _words(r) -> str:
    return ("; ".join(sorted(_lines(r))[:3]) or f"git ended with {r.returncode}")[:300]


def run(repo: str, box: dict, known: str = "") -> None:
    """`known`: the fault the last check found."""
    t0 = time.time()
    try:
        why = check(repo)
        if why and why != known:
            why = check(repo)          # git may have repacked meanwhile: a fault is one that stays
        box.update(ok=not why, why=why)
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        box.update(ok=None, why=f"the check did not end: {type(e).__name__}"[:300])
    box["took_s"] = int(time.time() - t0)
    box["done"] = True


# ---------------------------------------------------------------- the coordinator's part

def record(store, pid: str) -> dict:
    try:
        d = json.loads(store.meta(f"full_copy:{pid}") or "{}")
        return d if isinstance(d, dict) else {}
    except ValueError:
        return {}


def _days(P) -> float:
    return max(0.0, float(auto_get(P, "full_copy_check_days")))


def look(repo: str, now: float = 0) -> tuple:
    """(`whole`, was it a partial copy before?), looked at every ten minutes at most."""
    now = now or time.time()
    at, got = _seen.get(repo, (-1e18, None))
    if not 0 <= now - at < LOOK_S:
        try:
            got = (whole(repo), partial(repo))
        except (OSError, subprocess.SubprocessError):
            got = (None, False)
        _seen[repo] = (now, got)
    return got


def tick(c, P, start=None) -> list:
    """Take in a check that ended, start one that is due. Never raises."""
    out: list = []
    try:
        if c.tracks.is_track(P):
            return out
        now = c.clock()
        st = c.__dict__.setdefault("_full_copy", {}).setdefault(P.id, {"from": now})
        box = st.get("box")
        if box is not None:
            if not box.get("done"):
                return out
            st.pop("box")
            if box["ok"] is None:      # it says nothing about the copy: what is known of it stays
                d = {"why": box["why"], "digest": True, "text": project_say(P, "the full copy of the game on this machine: ") + f"{box['why']}; "
                     "tried again in a day"}
                c.store.set_meta(f"full_copy:{P.id}", json.dumps({**record(c.store, P.id), "tried": now}))
                c.store.event(P.id, "", "full_copy_checked", detail=d)
                return [*out, d]
            rec = {"at": now, "ok": box["ok"], "why": box["why"], "took_s": box["took_s"]}
            last = record(c.store, P.id)
            rec["last_ok"] = now if rec["ok"] else last.get("last_ok")
            rec["same"] = not rec["ok"] and last.get("ok") is False and last.get("why") == rec["why"]
            c.store.set_meta(f"full_copy:{P.id}", json.dumps(rec))
            d = {**rec, "digest": True, "text": project_say(P, "the full copy of the game on this machine: ")
                 + ("checked, nothing wrong" if rec["ok"] else f"the check failed: {rec['why']}")}
            c.store.event(P.id, "", "full_copy_checked", detail=d)
            out.append(d)
            # told once, until it is sound again; one that was partial and is not complete yet has no fault
            if not rec["ok"] and last.get("ok") is not False and not (st.get("was") and not last.get("last_ok")):
                d = {"kind": "full_copy", "alert_class": "watch", "title": f"{P.id}: " + project_say(P, "the full copy of the game has a fault"),
                     "text": f"git's weekly check of {P.profile.workspace} failed: {rec['why']}. This copy is meant to "
                             "hold the whole history (Fleet shows whether another machine does too). Nothing was changed. Do "
                             "not run git gc or repack there; fetch what is missing from the project's git server, or from a "
                             "backup. It is checked again in a day."}
                c.store.event(P.id, "", "operator_notice", detail=d)
                out.append(d)
            return out
        days, rec, repo = _days(P), record(c.store, P.id), str(P.profile.workspace)
        got, was = look(repo, now)
        if got is False and rec:                         # what was found counts for a whole copy only
            c.store.set_meta(f"full_copy:{P.id}", "{}")
        if not got or now - st["from"] < SETTLE_S:
            return out
        new = was and not rec.get("last_ok")             # fetched whole later, and never found complete
        if not days and not new:
            return out
        # a fault that stays the same is not read again every day
        if now - float(rec.get("at") or -1e18) < (days * DAY if not new and (rec.get("ok") or rec.get("same")) else AGAIN_S):
            return out
        if now - float(rec.get("tried") or -1e18) < AGAIN_S:
            return out
        st["was"], box = was, {}
        st["box"] = box
        args = (repo, box, str(rec.get("why") or ""))
        if start is not None:
            start(run, args)
        else:
            threading.Thread(target=run, args=args, daemon=True, name=f"fullcopy-{P.id}").start()
    except Exception as e:                                       # noqa: BLE001
        try:
            c.log(f"{P.id}: the check of the full copy: {type(e).__name__}: {e}")
        except Exception:                                        # noqa: BLE001
            pass
    return out


def view(store, P) -> dict:
    """For the router's Fleet page: {"whole", "at", "ok", "why", "last_ok"}; {} without a repository."""
    got, was = look(str(P.profile.workspace))
    if got is None:
        return {}
    rec = record(store, P.id)
    got = got and (not was or bool(rec.get("last_ok")))
    return {"whole": got, **{k: rec[k] for k in ("at", "ok", "why", "last_ok") if got and rec.get(k) is not None}}
