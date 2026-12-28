"""Studio hand edits: the drift guard (Roblox game factory plan 11, R2, D25, v0.181.327).

With studio_sync = mcp_push the push writes HEAD's scripts into Studio. A person may edit a
script in Studio by hand (the son works in Studio all day). The push records what it wrote
on each script (the FoundrySyncHash attribute). Before each push, a script Foundry made
(tagged) whose Studio source differs from both what was pushed last and HEAD is a hand edit:

  * the push leaves it alone (never overwrites a person's work);
  * it is exported to a branch, `studio-edits/<date>-<id>`, made on top of the commit that was
    pushed (the tag, only when it is an ancestor of HEAD) with the Studio sources in place:
    its own diff is the hand edits. Scripts pushed from different commits get one item per
    commit, at most 50 scripts each. With no such commit the branch sits on HEAD and only
    discard is offered (an own diff against HEAD would undo HEAD's changes);
  * it is recorded here, and the owner gets an Inbox item with three choices:
      accept   land the branch's own diff on the publish branch at the next safe point
               (the prep queue, kind branch), then the push brings Studio to HEAD;
      merge    a three-way `git merge` of the branch at the next safe point (prep queue kind
               merge: keeps HEAD's own changes to the same scripts when they do not overlap;
               a conflict fails the entry, nothing lands and the item opens again);
      discard  push HEAD over them (after a confirm that names the scripts): the push may
               overwrite exactly those scripts while their Studio source is still what was
               recorded.
  * until the owner answers, a sprint whose scope names one of those scripts waits; others go
    on. An item whose scripts Studio no longer holds at the recorded hash (edited again, or
    put back) is superseded. A gate whose sprint changes one of them stops (a tooling stop) instead of testing over
    the hand edit.

The record lives in the game repository's own git directory (shared by the main checkout and
its tracks: `<git common dir>/foundry/studio-edits.json`), so the gate (a separate process,
studio_gate.py) and the coordinator read and write the same file under a small lock file.

v0.181.329 (plan 11 R1): a Studio slot pushes too. Each Studio has its own place, so items and
discards carry the Studio they belong to (`studio`: the slot's id; none for the workstation's
own Studio, FOUNDRY_STUDIO_ID unset). A push supersedes, consumes and dedups only its own
Studio's entries. A slot's gate runs in the slot's own checkout: slots.py copies this record in
before the gate and hands back what the slot's push changed (hand_back): new items, with their
branches fetched and checked here, discards it used, and items it superseded.
"""

from __future__ import annotations

import contextlib
import fnmatch
import json
import math
import os
import re
import subprocess
import time
import uuid
from typing import Optional

from foundry_platform import no_window_kw

FEATURE = "studio_edits"
KIND = "studio_edits_answer"
CHOICES = ("accept", "merge", "discard")
KEY = "studio_edits_hold"
HASH_ATTR = "FoundrySyncHash"
BRANCH_PREFIX = "studio-edits/"
MAX_ITEMS = 50
MAX_DISCARDS = 500

_NO_WINDOW = no_window_kw()


def _git(repo: str, *args, env=None, inp: Optional[bytes] = None, timeout: float = 120):
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, input=inp,
                          env=env, timeout=timeout, **_NO_WINDOW)


def record_path(repo: str) -> str:
    """<git common dir>/foundry/studio-edits.json for the checkout `repo` (a track's
    worktree shares its main checkout's)."""
    r = _git(repo, "rev-parse", "--git-common-dir")
    if r.returncode != 0:
        raise OSError("git rev-parse --git-common-dir failed: "
                      + r.stderr.decode("utf-8", "replace")[:200])
    common = r.stdout.decode("utf-8", "replace").strip()
    if not os.path.isabs(common):
        common = os.path.join(repo, common)
    return os.path.join(os.path.normpath(common), "foundry", "studio-edits.json")


@contextlib.contextmanager
def _locked(path: str, wait_s: float = 20.0):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    lock = path + ".lock"
    end = time.time() + wait_s
    fd = None
    while fd is None:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:                                     # a lock left by a dead process
                if time.time() - os.path.getmtime(lock) > 120:
                    os.unlink(lock)
                    continue
            except OSError:
                pass
            if time.time() > end:
                raise TimeoutError(f"{lock} is held")
            time.sleep(0.1)
    try:
        yield
    finally:
        os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(lock)


def _read(path: str) -> dict:
    """The record ({items: [], discard: []} when there is none). An unreadable record never
    reads as "no hand edits": the caller stops. A file another process holds open for a
    moment (Windows) is read again."""
    for k in range(20):
        try:
            with open(path, encoding="utf-8") as f:
                d = json.load(f)
            if not isinstance(d, dict):
                raise ValueError("the record is not a JSON object")
            d.setdefault("items", [])
            d.setdefault("discard", [])
            return d
        except FileNotFoundError:
            return {"items": [], "discard": []}
        except PermissionError:
            if k == 19:
                raise
            time.sleep(0.05)
    raise OSError("unreachable")


def _write(path: str, d: dict) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, indent=1, sort_keys=True)
    for k in range(40):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:           # a reader holds the file open for a moment
            if k == 39:
                raise
            time.sleep(0.05)


def load(repo: str) -> dict:
    return _read(record_path(repo))


LIVE = ("open", "queued")


def update(repo: str, fn) -> dict:
    """fn(record) changes the record in place; written under the lock. Returns it. Items
    still open or queued are never trimmed."""
    p = record_path(repo)
    with _locked(p):
        d = _read(p)
        fn(d)
        closed = [i for i in d["items"] if i.get("state") not in LIVE]
        drop = {id(i) for i in closed[:max(0, len(closed) - MAX_ITEMS)]}
        d["items"] = [i for i in d["items"] if id(i) not in drop]
        d["discard"] = d["discard"][-MAX_DISCARDS:]
        _write(p, d)
        return d


def open_items(d: dict) -> list:
    """Items that still hold sprints: open (waiting for the answer) or queued (landing)."""
    return [i for i in d.get("items") or [] if i.get("state") in LIVE]


def studio_id() -> str:
    """The Studio this process pushes to: the slot's id (slots.py sets FOUNDRY_STUDIO_ID for
    a slot's gate), '' for the workstation's own Studio."""
    return re.sub(r"[^A-Za-z0-9_.-]", "", os.environ.get("FOUNDRY_STUDIO_ID", ""))[:64]


def studio_of(x: dict) -> str:
    return str((x or {}).get("studio") or "")


def discards(d: dict, sid: Optional[str] = None) -> set:
    """{(names tuple, studio hash)} the push to Studio `sid` (default: this process's) may
    overwrite once."""
    sid = studio_id() if sid is None else sid
    return {(tuple(x.get("names") or []), str(x.get("hash") or ""))
            for x in d.get("discard") or [] if studio_of(x) == sid}


def held(d: dict, sid: Optional[str] = None) -> set:
    """{(path, hash)} open or queued items of Studio `sid` already hold."""
    sid = studio_id() if sid is None else sid
    return {(s["path"], s["hash"]) for i in open_items(d) if studio_of(i) == sid
            for s in i.get("scripts") or []}


def _tag_studio(row: dict, sid: str) -> dict:
    if sid:
        row["studio"] = sid
    return row


# --------------------------------------------------------------------- the gate's side

_SHA = re.compile(r"[0-9a-f]{7,40}")
MAX_PER_ITEM = 50


def base_of(repo: str, tag: str, head: str) -> str:
    """The commit a script was pushed from (its FoundrySync tag), only when it is an
    ancestor of the commit being pushed; '' otherwise (the branch then has no base and only
    discard is offered: an own diff against HEAD would undo HEAD's changes)."""
    tag = str(tag or "").strip().lower()
    if not _SHA.fullmatch(tag):
        return ""
    r = _git(repo, "rev-parse", "--verify", "--quiet", f"{tag}^{{commit}}")
    if r.returncode != 0:
        return ""
    sha = r.stdout.decode().strip()
    if not head or _git(repo, "merge-base", "--is-ancestor", sha, head).returncode != 0:
        return ""
    return sha


def oldest_kept(repo: str, tag: str, head: str) -> list:
    """v0.181.378: a slot keeps the recent history only (slot_clean.py). When `tag` names a commit
    from before that, the oldest commits the slot has under `head`, newest first; else []."""
    tag = str(tag or "").strip().lower()
    if not head or not _SHA.fullmatch(tag) or _git(
            repo, "rev-parse", "--is-shallow-repository").stdout.strip() != b"true" or _git(
            repo, "rev-parse", "--verify", "--quiet", f"{tag}^{{commit}}").returncode == 0:
        return []
    return _git(repo, "rev-list", "--max-parents=0", "-n", "20", head).stdout.decode().split()


def _pushed_from(repo: str, e: dict, head: str) -> str:
    """base_of an edit, or, when the slot no longer has that commit, the oldest one it has whose copy
    of the script is the one that was pushed (`was`, its hash): the edit made on it is the same."""
    from .projects.roblox.studio_gate import fnv1a32_hex
    tag, was = e.get("tag") or "", str(e.get("was") or "")
    for sha in oldest_kept(repo, tag, head) if was else []:
        r = _git(repo, "cat-file", "blob", f"{sha}:{e['path']}")
        if r.returncode == 0 and fnv1a32_hex(r.stdout) == was:
            return sha
    return base_of(repo, tag, head)


def reconcile(repo: str, current: dict) -> None:
    """Close open items Studio no longer holds: a script whose Studio hash (current: {path:
    hash}) is no longer the recorded one was edited again (a newer item holds it) or put
    back. Queued items (answered, landing) are left alone."""
    try:
        d = load(repo)
    except FileNotFoundError:
        return
    sid = studio_id()            # another Studio's items are judged by that Studio's push
    stale = {i["id"] for i in d.get("items") or [] if i.get("state") == "open"
             and i.get("kind") != "import" and studio_of(i) == sid and any(
        s["path"] in current and current[s["path"]] != s["hash"] for s in i.get("scripts") or [])}
    if not stale:
        return

    def close(rec):
        for i in rec["items"]:
            if i.get("id") in stale and i.get("state") == "open":
                i.update(state="superseded", detail="Studio changed again since; a newer "
                         "item holds what it holds now (or the edit was put back)")
    update(repo, close)


def _mode(repo: str, rev: str, path: str) -> str:
    r = _git(repo, "ls-tree", rev, "--", path)
    m = r.stdout.decode("utf-8", "replace").split(" ", 1)[0] if r.returncode == 0 else ""
    return m if m in ("100644", "100755") else "100644"


def _branch(repo: str, base: str, edits: list, head: str, iid: str) -> str:
    branch = f"{BRANCH_PREFIX}{time.strftime('%Y-%m-%d', time.gmtime())}-{iid}"
    idx = os.path.join(os.path.dirname(record_path(repo)), f"index-{iid}")
    env = {**os.environ, "GIT_INDEX_FILE": idx}
    on = base or head
    try:
        _ok(_git(repo, "read-tree", on, env=env), "read-tree")
        for e in edits:
            h = _git(repo, "hash-object", "-w", "--stdin", inp=e["source"].encode("utf-8"))
            _ok(h, "hash-object")
            _ok(_git(repo, "update-index", "--add", "--cacheinfo",
                     f"{_mode(repo, on, e['path'])},{h.stdout.decode().strip()},{e['path']}",
                     env=env), "update-index")
        t = _git(repo, "write-tree", env=env)
        _ok(t, "write-tree")
        msg = ("Studio hand edits: " + ", ".join(e["path"] for e in edits[:8])
               + (" ..." if len(edits) > 8 else "")
               + f"\n\nExported by the push before writing HEAD {head[:12]} (left alone in Studio)."
               + ("" if base else "\nNo base: the commit these scripts were pushed from is not an "
                  "ancestor of HEAD, so this commit sits on HEAD and its diff is not the hand "
                  "edit alone.")
               + "\nAnswer it in the Inbox.")
        c = _git(repo, "-c", "user.name=Foundry", "-c", "user.email=foundry@localhost",
                 "commit-tree", t.stdout.decode().strip(), "-p", on, "-m", msg)
        _ok(c, "commit-tree")
        _ok(_git(repo, "update-ref", f"refs/heads/{branch}", c.stdout.decode().strip(), ""),
            "update-ref")
    finally:
        with contextlib.suppress(OSError):
            os.unlink(idx)
    return branch


def export(repo: str, edits: list, head: str) -> list:
    """Record hand edits found by the push. `edits`: [{path, names, hash, tag, source,
    gone?}]. Scripts an open or queued item already holds at the same hash add nothing. The
    rest are grouped by the commit they were pushed from (base_of), at most 50 per item;
    each group gets a branch on its base (nothing in the working tree changes) and an open
    item. Returns the new items. Runs under the record's lock (two pushes never record
    the same edit twice)."""
    p = record_path(repo)
    made: list = []
    sid = studio_id()
    with _locked(p):
        d = _read(p)
        have = held(d, sid)
        new = [e for e in edits if (e["path"], e["hash"]) not in have]
        groups: dict = {}
        for e in new:
            groups.setdefault(_pushed_from(repo, e, head), []).append(e)
        for base, rows in sorted(groups.items()):
            for k in range(0, len(rows), MAX_PER_ITEM):
                chunk = rows[k:k + MAX_PER_ITEM]
                iid = uuid.uuid4().hex[:8]
                branch = _branch(repo, base, chunk, head, iid)
                made.append(_tag_studio(
                    {"id": iid, "branch": branch, "base": base, "head": head,
                     "based": bool(base), "state": "open", "created": time.time(),
                     "scripts": [{"path": e["path"], "names": list(e["names"]),
                                  "hash": e["hash"], "gone": bool(e.get("gone"))}
                                 for e in chunk]}, sid))
        if made:
            d["items"] += made
            closed = [i for i in d["items"] if i.get("state") not in LIVE]
            drop = {id(i) for i in closed[:max(0, len(closed) - MAX_ITEMS)]}
            d["items"] = [i for i in d["items"] if id(i) not in drop]
            _write(p, d)
    return made


def _ok(r, what: str) -> None:
    if r.returncode != 0:
        raise OSError(f"git {what} failed: " + r.stderr.decode("utf-8", "replace")[:300])


# ----------------------------------------------------------------- the coordinator's side

def _repo(P) -> str:
    return str(getattr(P.profile, "workspace", "") or "")


def import_required(P) -> bool:
    """v0.181.328 (plan 11 R2, D24): [roblox] studio_import, a game that lives in Studio
    first; no sprint starts until its Studio import has landed."""
    from foundry_automation import roblox_settings as RS
    try:
        return RS.get(P, "studio_import", False) is True
    except Exception:                                            # noqa: BLE001
        return False


def applies(P) -> bool:
    """A project whose Studio sync is mcp_push has hand edits to guard; one that needs its
    Studio import has an import item (v0.181.328)."""
    from foundry_automation.studio_sync import mode_of
    try:
        if mode_of(P.profile) == "mcp_push":
            return True
    except Exception:                                            # noqa: BLE001
        pass
    return import_required(P)


def import_landed(d: dict) -> bool:
    """The landed import is kept at the record's top level (closed items are trimmed)."""
    return isinstance(d.get("import"), dict) and bool(d["import"].get("id"))


IMPORT_FILE = ".foundry/studio-import.json"     # the import commits it (studio_import.py)


def import_in_head(repo: str) -> bool:
    """HEAD holds the landed import's hashes file (any clone, any machine)."""
    return _git(repo, "cat-file", "-e", f"HEAD:{IMPORT_FILE}", timeout=30).returncode == 0


def import_added_at(repo: str, rev: str = "HEAD") -> str:
    """The commit that added the hashes file in rev's history (the import's landing), ''."""
    lg = _git(repo, "log", "--diff-filter=A", "-1", "--format=%H", rev, "--", IMPORT_FILE,
              timeout=60)
    sha = lg.stdout.decode().strip() if lg.returncode == 0 else ""
    return sha if _SHA.fullmatch(sha) else ""


def imported(repo: str, d: dict) -> tuple:
    """({names tuple: hash at import}, the commit that added the hashes file, {names tuple:
    repo path}) from the hashes file at HEAD; ({}, "", {}) when HEAD has no landed import (a
    branch cut before it landed included). Fails closed (ValueError) when HEAD's history
    holds the landing but lost the file, or the file does not hold the scripts: the push
    must not overwrite Studio work it can no longer tell from HEAD's."""
    r = _git(repo, "show", f"HEAD:{IMPORT_FILE}", timeout=60)
    landed = str((d.get("import") or {}).get("landed") or "") if import_landed(d) else ""
    in_history = bool(landed) and _git(repo, "merge-base", "--is-ancestor", landed, "HEAD",
                                       timeout=60).returncode == 0
    if r.returncode != 0:
        if in_history:
            raise ValueError(f"{IMPORT_FILE} is gone from HEAD, so scripts changed in Studio "
                             "since the import cannot be told apart; restore it")
        return {}, "", {}
    x = json.loads(r.stdout.decode("utf-8"))
    rows = x.get("scripts") if isinstance(x, dict) else None
    if not isinstance(rows, list) or not rows:
        raise ValueError(f"{IMPORT_FILE} at HEAD holds no scripts; restore it")
    out, paths = {}, {}
    for s in rows:
        if isinstance(s, dict) and isinstance(s.get("names"), list) and s.get("hash"):
            k = tuple(str(n) for n in s["names"])
            out[k] = str(s["hash"])
            paths[k] = str(s.get("path") or "")
    return out, import_added_at(repo), paths


IMPORT_NOT_RUN = "waiting for the Studio import: with the place open"


def import_notice(c, P) -> None:
    """v0.181.336 (gap audit): a game whose sprints wait for a Studio import nobody has run
    said so only on each sprint's line; one Inbox notice per project now (again only after
    the import landed and is needed once more)."""
    mkey = f"studio_import_needed:{P.id}"
    if c.store.meta(mkey):
        return
    c.store.set_meta(mkey, "1")
    c.store.event(P.id, "", "operator_notice", detail={
        "kind": "studio_import_needed", "alert_class": "watch",
        "title": f"{P.id}: run the Studio import",
        "text": (f"{P.id}'s sprints wait for its Studio import ([roblox] studio_import). With "
                 "the place open in Studio on your workstation, run `studio_gate --repo <the "
                 "checkout> --sync mcp_push import` in the checkout this coordinator uses, then "
                 "approve the import in the Inbox. Sprints start once it lands.")[:900]})


def _import_wait(P) -> str:
    """The readiness wait of a project that needs its Studio import ('' = landed)."""
    repo = _repo(P)
    if not repo or not os.path.isdir(repo):
        return "waiting for the Studio import: the project's checkout is not there yet"
    p = _path_for(repo)
    d = _read(p) if os.path.exists(p) else {"items": []}
    if import_landed(d) or import_in_head(repo):
        return ""
    w = next((i for i in open_items(d) if i.get("kind") == "import"), None)
    if w is None:
        return ("waiting for the Studio import: with the place open in Studio on the owner's "
                "workstation, run `studio_gate --repo <the checkout> --sync mcp_push import` in "
                "the checkout this coordinator uses, then approve it in the Inbox")
    if w.get("state") == "queued":
        return f"waiting for the Studio import ({w['branch']}) to land through Repo changes"
    return (f"waiting for the Studio import: approve or discard {w['branch']} in the Inbox "
            "(`studio_gate import --compare` checks it against Studio again)")


_PATHS: dict = {}


def _path_for(repo: str) -> str:
    p = _PATHS.get(repo)
    if p is None:
        p = _PATHS[repo] = record_path(repo)
    return p


def _matches(path: str, scope) -> bool:
    for s in scope or []:
        s = str(s).replace("\\", "/").strip()
        if s and (s == path or fnmatch.fnmatchcase(path, s) or path.startswith(s.rstrip("/") + "/")):
            return True
    return False


def items_for(P) -> list:
    """The project's open items ([] when it has none, or no record)."""
    repo = _repo(P)
    if not applies(P) or not repo or not os.path.isdir(repo):
        return []
    p = _path_for(repo)
    if not os.path.exists(p):
        return []
    return open_items(_read(p))


def deferred_for(P) -> list:
    """v0.181.337: the project's kept-back items (rec["deferred"]: a slot over its open cap)."""
    repo = _repo(P)
    if not applies(P) or not repo or not os.path.isdir(repo):
        return []
    p = _path_for(repo)
    return _rows(_read(p), "deferred") if os.path.exists(p) else []



def hold(c, P, t: dict, spec) -> str:
    """The wait text for a sprint whose scope names a script with an open hand edit ('' =
    none). Each new item raises one Inbox notice."""
    tid = t["task_id"]
    try:
        items = items_for(P)
    except (OSError, ValueError) as e:
        why = f"waiting: the Studio hand-edit record cannot be read ({e})"
        return why
    notice(c, P, items)
    if import_required(P):
        try:
            why = _import_wait(P)
        except (OSError, ValueError, subprocess.TimeoutExpired) as e:
            why = f"waiting for the Studio import: its record cannot be read ({e})"
        if why:
            if str((t.get("data") or {}).get(KEY) or "") != why:
                c.store.merge_data(P.id, tid, **{KEY: why})
            if why.startswith(IMPORT_NOT_RUN):
                import_notice(c, P)
            return why
        if c.store.meta(f"studio_import_needed:{P.id}"):
            c.store.set_meta(f"studio_import_needed:{P.id}", "")    # landed: a later need tells again
    scope = list(getattr(spec, "scope", None) or [])
    hit = [it for it in items if it.get("kind") != "import"
           and any(_matches(s["path"], scope) for s in it.get("scripts") or [])]
    had = str((t.get("data") or {}).get(KEY) or "")
    if not hit:
        # v0.181.337: a kept-back item (its slot is at its open cap) holds the scripts too:
        # the slot's push leaves them alone, so a sprint changing them would stop there
        try:
            back = [it for it in (deferred_for(P) if scope else [])
                    if any(_matches(str(s.get("path") or ""), scope)
                           for s in it.get("scripts") or [] if isinstance(s, dict))]
        except (OSError, ValueError):
            back = []
        if back:
            names = sorted({str(s.get("path")) for it in back for s in it.get("scripts") or []
                            if isinstance(s, dict) and _matches(str(s.get("path") or ""), scope)})
            why = (f"waiting: Studio hand edits in {studio_of(back[0])}'s Studio are kept back "
                   f"until the owner answers some of that Studio's open items in the Inbox: "
                   f"{', '.join(names[:6])}{' ...' if len(names) > 6 else ''}")
            if had != why:
                c.store.merge_data(P.id, tid, **{KEY: why})
            return why
        if had:
            c.store.merge_data(P.id, tid, **{KEY: None})
        return ""
    names = sorted({s["path"] for it in hit for s in it["scripts"] if _matches(s["path"], scope)})
    why = (f"waiting for the owner's answer on Studio hand edits ({hit[0]['branch']}): "
           f"{', '.join(names[:6])}{' ...' if len(names) > 6 else ''}. Accept, merge or "
           "discard them in the Inbox")
    if had != why:
        c.store.merge_data(P.id, tid, **{KEY: why})
    return why


def notice(c, P, items: list) -> None:
    """One Inbox notice per new item (the item itself, with its buttons, comes with the
    heartbeat's studio_edits block). Called from each heartbeat and each sprint start."""
    for it in [i for i in items if i.get("state") == "open"]:
        mkey = f"studio_edits_notice:{P.id}:{it['id']}"
        if c.store.meta(mkey):
            continue
        c.store.set_meta(mkey, "1")
        paths = [s["path"] for s in it.get("scripts") or []]
        if it.get("kind") == "import":
            c.store.event(P.id, "", "operator_notice", detail={
                "kind": "studio_import", "alert_class": "watch",
                "title": f"{P.id}: Studio import of {it.get('taken') or len(paths)} script(s)",
                "text": (f"The Studio import put the place's scripts on branch {it['branch']} "
                         "(nothing in Studio changed). Approve it in the Inbox to land it "
                         "through Repo changes, or discard it and import again. Sprints wait "
                         "until it lands.")[:900]})
            continue
        c.store.event(P.id, "", "operator_notice", detail={
            "kind": "studio_edits", "alert_class": "watch",
            "title": f"{P.id}: Studio hand edits to {len(paths)} script(s)",
            "text": (f"The push found scripts edited by hand in Studio and left them alone: "
                     f"{', '.join(paths[:8])}. They are on branch {it['branch']}. Accept, "
                     "merge or discard them in the Inbox; sprints that change them wait.")[:900]})


def status(projects: dict) -> dict:
    """The heartbeat block: {project: {"items": [...]}} for projects with open items."""
    out = {}
    for pid, P in sorted((projects or {}).items()):
        try:
            items = items_for(P)
        except (OSError, ValueError) as e:
            out[pid] = {"items": [], "error": f"the record cannot be read ({e})"[:200]}
            continue
        if items:
            out[pid] = {"items": [{"id": i["id"], "branch": i["branch"], "state": i["state"],
                                   "kind": i.get("kind") or "edits",
                                   "taken": int(i.get("taken") or 0),
                                   "based": i.get("based", True) is not False,
                                   "created": i.get("created"),
                                   "studio": studio_of(i)[:64],
                                   "scripts": [s["path"] for s in i.get("scripts") or []]
                                   [:MAX_PER_ITEM],
                                   "detail": str(i.get("detail") or "")[:300]}
                                  for i in items]}
    return out


class EditsError(Exception):
    pass


# --------------------------------------------------------- a Studio slot's push (R1, v0.181.329)

_ITEM_ID = re.compile(r"[0-9a-f]{8}")
_EDIT_BRANCH = re.compile(r"studio-edits/[0-9]{4}-[0-9]{2}-[0-9]{2}-([0-9a-f]{8})")
MAX_OPEN_PER_STUDIO = 20          # a slot adds no more open items than this (it is another box)
_HASH = re.compile(r"[0-9a-f]{8}")
_FULL_SHA = re.compile(r"[0-9a-f]{40}")


def _safe_path(p) -> bool:
    return (isinstance(p, str) and 0 < len(p) <= 300 and not p.startswith(("/", "\\"))
            and ":" not in p and "\\" not in p and ".." not in p.split("/")
            and not any(ord(ch) < 32 for ch in p))


def clean_item(i, sid: str) -> Optional[dict]:
    """A new open item a slot's push reported, rebuilt from checked fields only (None when
    anything is off). The slot is another machine: nothing it sends is taken as it is."""
    if not isinstance(i, dict) or studio_of(i) != sid or i.get("state") != "open":
        return None
    iid, branch = str(i.get("id") or ""), str(i.get("branch") or "")
    m = _EDIT_BRANCH.fullmatch(branch)
    if not _ITEM_ID.fullmatch(iid) or not m or m.group(1) != iid or i.get("kind"):
        return None
    base, head = str(i.get("base") or ""), str(i.get("head") or "")
    if (base and not _FULL_SHA.fullmatch(base)) or not _FULL_SHA.fullmatch(head):
        return None
    rows = i.get("scripts")
    if not isinstance(rows, list) or not 0 < len(rows) <= MAX_PER_ITEM:
        return None
    scripts = []
    for s in rows:
        if not isinstance(s, dict) or not _safe_path(s.get("path")) \
                or not _HASH.fullmatch(str(s.get("hash") or "")):
            return None
        names = s.get("names")
        if not isinstance(names, list) or not 0 < len(names) <= 32 or not all(
                isinstance(n, str) and 0 < len(n) <= 100 for n in names):
            return None
        scripts.append({"path": s["path"], "names": list(names), "hash": s["hash"],
                        "gone": s.get("gone") is True})
    try:
        created = float(i.get("created") or time.time())
    except (TypeError, ValueError):
        created = time.time()
    if not math.isfinite(created) or not 1.5e9 < created < 4e9:
        created = time.time()
    return {"id": iid, "branch": branch, "base": base, "head": head, "based": bool(base),
            "state": "open", "created": created, "studio": sid, "scripts": scripts}


def check_branch(repo: str, it: dict, head: str, ref: str = "", mapped=None) -> str:
    """'' when the fetched commit (`ref`, default the item's branch) is what the item says: one
    commit on the item's base (or, with none, its head), that base on `head` (the commit the
    slot pushed), a diff that only changes or adds the item's scripts as plain files, and every
    script one the push maps there: mapped(rev) -> {path: names tuple} of the Luau files the
    push writes for rev (the slot names the scripts, so the coordinator checks them against its
    own map: a slot can never land a hook, a workflow or the project map). Otherwise why not."""
    ref = ref or f"refs/heads/{it['branch']}"
    r = _git(repo, "rev-list", "--parents", "-n", "1", ref)
    parts = r.stdout.decode().split() if r.returncode == 0 else []
    parent = it["base"] or it["head"]
    if len(parts) != 2 or parts[1] != parent:
        return "its commit does not sit on the commit the item names"
    if it["head"] != head:
        return "it was made by a push of another commit"
    if it["base"] and _git(repo, "merge-base", "--is-ancestor", it["base"],
                           it["head"]).returncode != 0:
        return "its base is not on the pushed commit"
    d = _git(repo, "diff", "--raw", "--no-renames", "--no-abbrev", "-z", parent, parts[0])
    if d.returncode != 0:
        return "its diff cannot be read"
    try:
        fields = d.stdout.decode("utf-8").split("\0")
    except UnicodeDecodeError:
        return "its diff names a path that is not UTF-8"
    changed = set()
    for k in range(0, len(fields) - 1, 2):
        meta, path = fields[k], fields[k + 1]
        bits = meta.lstrip(":").split()
        if len(bits) < 5 or bits[1] not in ("100644", "100755") or bits[4] not in ("M", "A"):
            return f"it changes {path} in a way a hand edit never does ({' '.join(bits[1:2] + bits[4:5])})"
        changed.add(path)
    if not changed:
        return "its commit changes nothing"
    if not changed <= {s["path"] for s in it["scripts"]}:
        return "it changes files the item does not name"
    if mapped is None:
        return "the push's map cannot be read here"
    try:
        at_head = mapped(it["head"])
        at_base = mapped(it["base"]) if it["base"] else at_head
    except Exception as e:                                       # noqa: BLE001
        return f"the push's map cannot be read ({type(e).__name__})"
    for s in it["scripts"]:
        want = (at_base if s["gone"] else at_head).get(s["path"])
        if want is None or tuple(want) != tuple(s["names"]):
            return f"{s['path']} is not a script the push maps there"
    return ""


def hand_back(repo: str, sid: str, sent: dict, got: dict, head: str, fetch,
              mapped=None, resume: bool = False) -> dict:
    """Take what Studio `sid`'s push (a slot's gate, run on a copy of the record: `sent`)
    changed in its copy (`got`) into the record of `repo`: new open items (fetch(item) brings
    its branch here as refs/heads/<branch> and returns True; the branch is checked, and a bad
    one is deleted and left out), the discards it used, and the items it superseded. Answers
    given here meanwhile are never undone. Returns {added, refused, used, superseded}.
    `resume` (v0.181.337): a leftover hand-back run again; a branch it already made at the
    same commit is adopted after the full check instead of refused."""
    out = {"added": [], "refused": [], "used": 0, "superseded": 0, "deferred": []}
    if not sid or not isinstance(got, dict):
        return out
    r = _git(repo, "rev-parse", "--verify", "--quiet", f"{head}^{{commit}}")
    head = r.stdout.decode().strip() if r.returncode == 0 else str(head or "")
    if not isinstance(sent, dict):
        sent = {}
    # v0.181.337: `sent` is the whole record as read before the gate; its kept-back items
    # (rec["deferred"], not items) count as new again and take no room
    had_deferred = any(studio_of(x) == sid for x in _rows(sent, "deferred"))
    kept_back = {str(x.get("id")): x for x in _rows(sent, "deferred") if studio_of(x) == sid}
    try:
        # an item the record already holds (a hand-back that was cut off after it wrote, run
        # again from the leftover note) is skipped, never refused as a clash
        have_now = {str(i.get("id")) for i in _rows(load(repo), "items")}
    except Exception:                                            # noqa: BLE001
        have_now = set()
    sent_ids = {str(i.get("id")) for i in _rows(sent, "items")}

    def keys(rec):
        return {(tuple(x["names"]), str(x.get("hash") or "")) for x in _rows(rec, "discard")
                if studio_of(x) == sid and isinstance(x.get("names"), list)
                and all(isinstance(n, str) for n in x["names"])}
    # worked out before any branch is made: nothing the slot sends can raise after that
    used = keys(sent) - keys(got)
    sent_open = {str(i.get("id")) for i in _rows(sent, "items")
                 if studio_of(i) == sid and i.get("state") == "open"}
    sup = {str(i.get("id")) for i in _rows(got, "items")
           if studio_of(i) == sid and i.get("state") == "superseded"} & sent_open
    room = MAX_OPEN_PER_STUDIO - sum(1 for i in open_items(sent) if studio_of(i) == sid)
    seen = set()
    new = []
    # the slot's copy holds the items sent to it first: the window is over the rest only
    for i in [x for x in _rows(got, "items")
              if str(x.get("id")) not in sent_ids][-(MAX_ITEMS + MAX_DEFERRED):]:
        if str(i.get("id")) in have_now or i.get("state") != "open":
            continue
        it = clean_item(i, sid)
        if it is not None and resume:
            it["_resume"] = True
        if it is None:
            out["refused"].append((str(i.get("id"))[:20], "not an item this slot's push makes"
                                   + (" (the slot's Foundry is older than v0.181.329: "
                                      "update the slot's Foundry)"
                                      if studio_of(i) != sid else "")))
            continue
        if it["id"] not in seen:
            seen.add(it["id"])
            k = kept_back.get(it["id"])
            if k is not None and all(it.get(f) == k.get(f) for f in
                                     ("branch", "base", "head", "scripts")):
                # v0.181.337: an item kept back at an earlier gate is checked against the
                # commit that gate pushed (the coordinator's own note of it), not this one
                it["_pushed"] = str(k.get("pushed") or head)
            new.append(it)
    kept: set = set()
    try:
        _take(repo, sid, head, new, room, fetch, mapped, out)
        if out["added"] or used or sup or out["deferred"] or had_deferred:
            _record(repo, sid, out, used, sup, kept)
    finally:
        for it in out["added"]:                 # a branch no item holds is never left behind
            if it["id"] not in kept and not it.get("_adopted"):
                _git(repo, "update-ref", "-d", f"refs/heads/{it['branch']}", it["_sha"])
        if out["refused"]:
            _note_refused(repo, sid, out["refused"])
    out["added"] = [{k: v for k, v in it.items() if k not in ("_sha", "_pushed", "_resume", "_adopted")}
                    for it in out["added"] if it["id"] in kept]
    out["deferred"] = [it["id"] for it in out["deferred"]]
    return out


MAX_REFUSED = 50
MAX_DEFERRED = 50                  # per Studio


def _note_refused(repo: str, sid: str, refused: list) -> None:
    """v0.181.336 (gap audit): items a slot handed back that were refused (a bad or forged
    branch, a slot Foundry too old, too many open) are kept in the record's `refused` list;
    the coordinator raises one watch alert for each (refused_notice). Best effort: the gate
    line already says it."""
    now = time.time()

    def fn(rec):
        have = [x for x in rec.get("refused") or [] if isinstance(x, dict)]
        known = {(x.get("studio"), x.get("id")) for x in have}
        for i, why in refused:
            if (sid, str(i)) not in known:
                have.append({"studio": sid, "id": str(i)[:40], "why": str(why)[:300], "ts": now})
        rec["refused"] = have[-MAX_REFUSED:]
    try:
        update(repo, fn)
    except Exception:                                            # noqa: BLE001
        pass


def refused_notice(c, P) -> None:
    """One watch alert per refused hand-back (the record's `refused` list). A slot whose
    Foundry is too old to make items this one takes is told to update."""
    repo = _repo(P)
    if not applies(P) or not repo or not os.path.isdir(repo):
        return
    p = _path_for(repo)
    if not os.path.exists(p):
        return
    rec = _read(p)
    # v0.181.337: a slot with items kept back (its open items at the cap): one alert per slot
    waiting: dict = {}
    for x in _rows(rec, "deferred"):
        waiting[studio_of(x)] = waiting.get(studio_of(x), 0) + 1
    mkey = f"studio_edits_deferred:{P.id}"
    try:
        told = set(json.loads(c.store.meta(mkey) or "[]"))
    except (ValueError, TypeError):
        told = set()
    if told - set(waiting) or set(waiting) - told:
        c.store.set_meta(mkey, json.dumps(sorted(set(waiting))))   # a slot told again later
    for sid, n in waiting.items():
        if sid in told:
            continue
        c.store.event(P.id, "", "operator_notice", detail={
            "kind": "studio_edits_waiting", "alert_class": "watch",
            "title": f"{P.id}: {sid} has more Studio hand edits waiting",
            "text": (f"Slot {sid} already has {MAX_OPEN_PER_STUDIO} open hand-edit items, so "
                     f"{n} more wait in the slot until some are answered (Inbox → Studio hand "
                     "edits). Nothing is lost; they come in after the slot's next gate.")[:900]})
    for x in [r for r in rec.get("refused") or [] if isinstance(r, dict)]:
        mkey = f"studio_edits_refused:{P.id}:{x.get('studio')}:{x.get('id')}"
        if c.store.meta(mkey):
            continue
        c.store.set_meta(mkey, "1")
        old = "older than v0.181.329" in str(x.get("why") or "")
        c.store.event(P.id, "", "operator_notice", detail={
            "kind": "studio_edits_refused", "alert_class": "watch",
            "title": f"{P.id}: a Studio hand edit from {x.get('studio')} was refused",
            "text": (f"Slot {x.get('studio')} handed back hand-edit item {x.get('id')}, and it "
                     f"was refused: {x.get('why')}. "
                     + ("Update the slot when it is idle: on the slot, `foundry-slot update` (Fleet "
                   "lists the slot's image)."
                        if old else "Nothing was taken from it; the edit stays in the slot's "
                        "Studio. If you did not expect hand edits there, check who can reach "
                        "the slot."))[:900]})


def _rows(rec, key: str) -> list:
    v = rec.get(key) if isinstance(rec, dict) else None
    return [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []


def _take(repo, sid, head, new, room, fetch, mapped, out) -> None:
    """Fetch and check each new item's branch; a good one becomes refs/heads/<branch> and is
    added to out["added"] (with its sha), a bad one is refused. The quarantine ref goes."""
    for it in new:
        if len(out["added"]) >= room:
            # v0.181.337 (gap audit): kept back, not refused: the slot gets it again in its
            # copy of the record (for_slot), so its pushes do not make it anew each gate, and
            # it is handed back once the owner has answered some (one alert per slot)
            it["_pushed"] = it.get("_pushed") or head
            out.setdefault("deferred", []).append(it)
            continue
        ref = f"refs/heads/{it['branch']}"
        incoming = f"refs/foundry/incoming/{it['id']}"
        e = _git(repo, "rev-parse", "--verify", "--quiet", ref)
        existing = e.stdout.decode().strip() if e.returncode == 0 else ""
        if existing and not it.get("_resume"):
            out["refused"].append((it["id"], "a branch of that name is already here"))
            continue
        sha, why = "", ""
        try:
            try:
                ok = bool(fetch(it, incoming))
            except Exception as e:                               # noqa: BLE001
                ok, why = False, f"its branch could not be fetched ({type(e).__name__})"
            else:
                why = "" if ok else "its branch could not be fetched"
            if ok:
                v = _git(repo, "rev-parse", "--verify", "--quiet", incoming)
                sha = v.stdout.decode().strip() if v.returncode == 0 else ""
                why = check_branch(repo, it, it.get("_pushed") or head, ref=incoming,
                                   mapped=mapped) if sha \
                    else "its branch could not be fetched"
            if not why and existing:
                # v0.181.337: a hand-back cut off after it made this branch and before the
                # record was written, run again from the leftover note: the same commit,
                # checked again in full, is adopted; any other commit is refused
                if existing != sha:
                    why = "a branch of that name is already here"
                else:
                    it["_adopted"] = True       # not this run's to delete if left out
            elif not why and _git(repo, "update-ref", ref, sha, "").returncode != 0:
                why = "a branch of that name is already here"      # create only, never move
        except (subprocess.SubprocessError, OSError) as e:
            why = f"its branch could not be checked ({type(e).__name__})"
        finally:
            try:
                _git(repo, "update-ref", "-d", incoming)
            except (subprocess.SubprocessError, OSError):
                pass
        if why:
            out["refused"].append((it["id"], why))
            continue
        it["_sha"] = sha
        out["added"].append(it)


def _record(repo, sid, out, used, sup, kept) -> None:
    """Write the added items, the superseded ones and the used discards into the record;
    `kept` gets the ids of the items written (empty again when the write fails)."""
    def fn(rec):
        have = {i.get("id") for i in rec["items"]}
        held_here = held(rec, sid)
        for it in out["added"]:
            if it["id"] not in have and not all(
                    (s["path"], s["hash"]) in held_here for s in it["scripts"]):
                rec["items"].append({k: v for k, v in it.items()
                                     if k not in ("_sha", "_pushed", "_resume", "_adopted")})
                kept.add(it["id"])
        for i in rec["items"]:
            if i.get("id") in sup and studio_of(i) == sid and i.get("state") == "open":
                i.update(state="superseded", detail="Studio changed again since; a newer "
                         "item holds what it holds now (or the edit was put back)")
                out["superseded"] += 1
        before = len(rec["discard"])
        rec["discard"] = [x for x in rec["discard"] if not (
            studio_of(x) == sid
            and (tuple(x.get("names") or []), str(x.get("hash") or "")) in used)]
        out["used"] = before - len(rec["discard"])
        # v0.181.337: this Studio's kept-back items are exactly the ones kept back this time
        # (the slot hands back every open item of its copy that is not in the record)
        rec["deferred"] = [x for x in _rows(rec, "deferred") if studio_of(x) != sid] + [
            {**{k: v for k, v in it.items() if k not in ("_sha", "_pushed", "_resume", "_adopted")},
             "pushed": it.get("_pushed") or ""}
            for it in (out.get("deferred") or [])[:MAX_DEFERRED]]
    try:
        update(repo, fn)
    except BaseException:
        kept.clear()
        raise


def _sent_path(repo: str, sid: str) -> str:
    return os.path.join(os.path.dirname(record_path(repo)),
                        "slot-sent-" + re.sub(r"[^A-Za-z0-9_.-]", "", sid)[:64] + ".json")


def note_sent(repo: str, sid: str, sent: dict, head: str) -> None:
    """v0.181.337 (gap audit): the record as copied to slot `sid` before its gate, kept here
    (never on the slot) until its hand-back is done: a gate wrapper killed in between leaves
    it, and the slot's next gate hands back the leftover first (pending_sent)."""
    p = _sent_path(repo, sid)
    os.makedirs(os.path.dirname(p), exist_ok=True)   # a new game has no record folder yet
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"sent": sent, "head": str(head or ""), "ts": time.time()}, f)
    os.replace(tmp, p)


def pending_sent(repo: str, sid: str) -> Optional[dict]:
    try:
        with open(_sent_path(repo, sid), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) and isinstance(d.get("sent"), dict) else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def clear_sent(repo: str, sid: str) -> None:
    try:
        os.remove(_sent_path(repo, sid))
    except (OSError, ValueError, subprocess.SubprocessError):
        pass


def slot_left(P, sid: str) -> int:
    """v0.181.337 (gap audit): slot `sid` left the project (moved to another one). Its open
    items that can only be discarded (Foundry cannot tell their base) are closed and stop
    holding sprints: a discard would only matter to the slot's next push, which is another
    project's now. Its discards and kept-back items go too. Items that can still be
    accepted or merged stay open. Returns how many were closed. Never raises."""
    repo = _repo(P)
    if not sid or not applies(P) or not repo or not os.path.isdir(repo):
        return 0
    n = [0]

    def fn(rec):
        for i in rec["items"]:
            if studio_of(i) == sid and i.get("state") == "open" and i.get("based") is False \
                    and not i.get("kind"):
                i.update(state="closed", answered=time.time(), actor="slot pool",
                         detail=f"{sid} left {P.id}: its Studio is another project's now, so "
                                "there is nothing to discard (the branch stays)")
                n[0] += 1
        rec["discard"] = [x for x in rec["discard"] if studio_of(x) != sid]
        rec["deferred"] = [x for x in _rows(rec, "deferred") if studio_of(x) != sid]
    try:
        update(repo, fn)
        clear_sent(repo, sid)
    except Exception:                                            # noqa: BLE001
        return 0
    return n[0]


def for_slot(d: dict, sid: str) -> dict:
    """The copy of the record a slot's push needs: its own Studio's items and discards (no
    one's names, no queue ids, no details) and the landed import. Nothing of other Studios."""
    keep = ("id", "branch", "base", "head", "based", "state", "created", "studio", "scripts")
    # v0.181.337: the items kept back for this Studio go to it as open too, so its push does
    # not make them again (they are handed back again after each of its gates)
    return {"items": [{k: i[k] for k in keep if k in i} for i in d.get("items") or []
                      if isinstance(i, dict) and studio_of(i) == sid and not i.get("kind")]
            + [{**{k: x[k] for k in keep if k in x}, "state": "open", "deferred": True}
               for x in _rows(d, "deferred") if studio_of(x) == sid],
            "discard": [{"names": x.get("names"), "hash": x.get("hash"), "studio": sid}
                        for x in d.get("discard") or []
                        if isinstance(x, dict) and studio_of(x) == sid],
            **({"import": {k: d["import"].get(k) for k in ("id", "landed")}}
               if isinstance(d.get("import"), dict) else {})}


def _track_only(P, repo: str, sha: str) -> bool:
    """The commit brings changes main does not have: a merge was being tested when it was pushed.
    By content, so a commit main has under another id counts as main's, and a track that was
    rebased since does not hide the old one."""
    main = f"refs/heads/{getattr(P.profile, 'branch', '') or 'main'}"
    if _git(repo, "merge-base", "--is-ancestor", sha, main).returncode != 1:
        return False
    r = _git(repo, "cherry", main, sha)
    return r.returncode != 0 or any(x.startswith(b"+") for x in r.stdout.splitlines())


def answer(c, P, item_id: str, choice: str, confirm=None, actor: str = "operator") -> str:
    """The owner's answer. Returns what was done (raises EditsError when refused)."""
    if choice not in CHOICES:
        raise EditsError(f"choice is one of {', '.join(CHOICES)}")
    if not applies(P):
        raise EditsError(f"{P.id} does not push to Studio (studio_sync is not mcp_push)")
    repo = _repo(P)
    d = load(repo)
    it = next((i for i in d.get("items") or [] if i.get("id") == item_id), None)
    if it is None:
        raise EditsError(f"no Studio hand-edit item {item_id}")
    if it.get("state") != "open":
        raise EditsError(f"item {item_id} is already {it.get('state')}")
    paths = [s["path"] for s in it.get("scripts") or []]
    imp = it.get("kind") == "import"
    if imp and choice == "merge":
        raise EditsError("a Studio import is approved (accept) or discarded")
    if choice != "discard" and it.get("based") is False:
        raise EditsError("Foundry cannot tell which commit these scripts were pushed from (it "
                         "is not on HEAD), so accept or merge could undo HEAD's own changes. "
                         f"Compare branch {it['branch']} by hand and commit what you keep, or "
                         "discard")
    if choice != "discard" and it.get("base") and _track_only(P, repo, it["base"]):
        raise EditsError("these scripts were pushed from a track's code that is not merged yet: "
                         "accept or merge would bring that code along. Answer again when the "
                         f"track is merged, compare branch {it['branch']} by hand, or discard")
    if choice == "discard":
        # the confirm names the scripts: a stale page never discards a newer edit
        if sorted(confirm or []) != sorted(paths):
            raise EditsError("discard needs a confirm that names exactly the item's scripts: "
                             + ", ".join(paths))

        def disc(rec):
            for i in rec["items"]:
                if i.get("id") == item_id and i.get("state") == "open":
                    i.update(state="discarded", answered=time.time(), actor=str(actor)[:80])
                    if not imp:          # an import's scripts are untagged: nothing to write
                        rec["discard"] += [_tag_studio({"names": s["names"], "hash": s["hash"],
                                                        "item": item_id}, studio_of(i))
                                           for s in i.get("scripts") or []]
        update(repo, disc)
        if imp:
            return "discarded: run `studio_gate import` again"
        return f"discarded: the next push writes HEAD over {len(paths)} script(s)"
    from . import prep_queue
    if not prep_queue.settings(P).get("enabled"):
        raise EditsError("accept and merge land through Repo changes, which is off for "
                         f"{P.id}: turn it on (Automation → Settings), or discard")
    if imp:
        e = prep_queue.add(c, P.id, "branch", f"Studio import ({it['branch']})",
                           source=it["branch"], body=f"Approved in the Inbox: "
                           f"{it.get('taken') or len(paths)} script(s) from the place",
                           actor=str(actor)[:80])
    elif choice == "accept":
        e = prep_queue.add(c, P.id, "branch", f"Studio hand edits accepted ({it['branch']})",
                           source=it["branch"], body="Accepted in the Inbox: "
                           + ", ".join(paths[:20]), actor=str(actor)[:80])
    else:
        # a three-way merge, committed through the project's hooks; a conflict fails the
        # entry (nothing lands) and the item opens again
        e = prep_queue.add(c, P.id, "merge", f"Studio hand edits merged ({it['branch']})",
                           source=it["branch"], body="Merged in the Inbox: "
                           + ", ".join(paths[:20]), actor=str(actor)[:80])

    def q(rec):
        for i in rec["items"]:
            if i.get("id") == item_id and i.get("state") == "open":
                i.update(state="queued", answered=time.time(), actor=str(actor)[:80],
                         choice=choice, prep_id=e.get("id"))
    update(repo, q)
    return f"{choice}: queued as repo change {e.get('id')} (lands at the next safe point)"


def settle(c, P) -> None:
    """A queued item closes when its repo change landed; a failed one opens again."""
    repo = _repo(P)
    if not applies(P) or not repo or not os.path.isdir(repo):
        return
    try:
        p = _path_for(repo)
        if not os.path.exists(p):
            return
        items = [i for i in _read(p).get("items") or [] if i.get("state") == "queued"]
    except (OSError, ValueError):
        return
    if not items:
        return
    from . import prep_queue
    done = {}
    for i in items:
        try:
            e = prep_queue.get(c.store, str(i.get("prep_id") or ""))
        except Exception:                                        # noqa: BLE001
            continue                    # read again at the next heartbeat
        if e is None:
            # the repo change is gone (removed from the queue's store): answer again
            done[i["id"]] = ("open", "its repo change is gone; answer again", "")
            continue
        st = str(e.get("status") or "")
        if st in prep_queue.DONE:
            done[i["id"]] = ("done", "", str(e.get("sha") or ""))
        elif st in ("failed", "removed"):
            log = e.get("log") or []
            last = str((log[-1] or {}).get("msg") or "") if log and isinstance(log[-1], dict) else ""
            done[i["id"]] = ("open", f"the repo change {st}: {last}"[:300], "")
    if not done:
        return

    def apply(rec):
        for i in rec["items"]:
            if i.get("id") in done and i.get("state") == "queued":
                st, why, sha = done[i["id"]]
                i["state"] = st
                if why:
                    i["detail"] = why
                if st == "done" and i.get("kind") == "import":
                    # v0.181.328: kept for good (sprints may start; the push knows each
                    # imported script's hash, so a Studio edit since the import is kept)
                    sha = sha or import_added_at(repo)
                    i["landed"] = sha
                    rec["import"] = {"id": i["id"], "branch": i.get("branch"), "landed": sha,
                                     "ts": time.time()}
                if st == "done" and i.get("kind") != "import":
                    # landed: HEAD now holds the edit (accept) or a merge of it, so the push may
                    # write HEAD over exactly these Studio sources
                    rec["discard"] += [_tag_studio({"names": s["names"], "hash": s["hash"],
                                                    "item": i["id"]}, studio_of(i))
                                       for s in i.get("scripts") or []]
    update(repo, apply)
