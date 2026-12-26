"""`python -m foundry_coordinator kit status|upgrade`: keep a seeded game's kit files current
(v0.181.334, Roblox game factory plan phase 6, section 4 "Kit version").

The seed wrote .foundry/kit.lock: the kit version, the seed's options and token values, and the
sha256 of every file it rendered. `kit upgrade` renders the kit Foundry ships now with those same
options and values and compares, file by file, three versions: what the lock says the kit wrote,
what the kit writes now, and what the game holds at HEAD.

  kit unchanged                  nothing to do
  game never edited it           taken: the new kit file (added, changed or deleted)
  game already holds the new one the lock just notes it
  game edited it, kit changed    a sprint: KIT-<version> in docs/SPRINTS.md and a row in
                                 docs/MASTER_ORDER.md, with the kit's own change for each file
                                 in docs/progress/KIT-<version>_UPGRADE.md
  game deleted it                left out (the game's choice), named in the report

Everything goes on one branch, kit/upgrade-<version>-<id>, on top of HEAD, written with git
plumbing: the working tree, the index and the checked-out branch are untouched. The branch lands
as a Repo change (prep queue, kind branch) at a safe point, through the game's own hooks; with
--queue PROJECT this command queues it, otherwise it prints the command. Nothing is pushed.

The kit's change for an edited file is a diff from the kit file the game was seeded (or last
upgraded) with to the new one. That older kit file is found in this Foundry checkout's git
history (the commit whose template renders to the lock's hash); a release copy without history
gives the whole new file instead.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Optional

from . import newgame as NG

BRANCH_PREFIX = "kit/upgrade-"
NOTES_MAX = 400_000                 # the upgrade notes file, bytes (diffs are cut beyond it)
FILE_DIFF_MAX = 60_000              # one file's diff in the notes
HISTORY_MAX = 200                   # commits read per file to find the older kit file
VERSION_RE = re.compile(r"^[0-9]+(\.[0-9]+){1,3}$")


class KitError(Exception):
    pass


def _git(repo, *args, inp: Optional[bytes] = None, env=None, timeout: float = 300):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, input=inp,
                          env=env, timeout=timeout)


def _ok(r, what: str) -> str:
    if r.returncode != 0:
        raise KitError(f"git {what} failed: " + r.stderr.decode("utf-8", "replace")[:300])
    return r.stdout.decode("utf-8", "replace").strip()


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def same(data: Optional[bytes], h: Optional[str]) -> bool:
    """`data` is what the lock hashed as `h`. A text file rendered with CRLF (a Foundry checkout
    with core.autocrlf) is committed LF by the game's .gitattributes: that counts as the same."""
    if data is None or not h:
        return False
    if sha(data) == h:
        return True
    if b"\r\n" not in data and b"\n" in data and NG._is_text(data):
        return sha(data.replace(b"\n", b"\r\n")) == h
    return False


def lf(data: bytes) -> bytes:
    """Text as the game keeps it (LF; its .gitattributes say eol=lf); binary unchanged."""
    return data.replace(b"\r\n", b"\n") if NG._is_text(data) else data


# --------------------------------------------------------------------------- reading the game

def has_head(repo) -> bool:
    return _git(repo, "rev-parse", "--verify", "--quiet", "HEAD^{commit}").returncode == 0


_SEEN: dict = {}


def version_on_disk(repo) -> str:
    """The kit version in the checkout's lock, for the game card (v0.181.371): "" when the
    game is not on the kit. Read again only when the file changed, so every heartbeat can ask;
    raises when the lock is there and cannot be read."""
    p = Path(repo) / NG.LOCK_REL
    try:
        st = p.stat()
    except FileNotFoundError:
        if not Path(repo).is_dir():
            raise                           # the checkout itself is not there: not known
        return ""
    key = (st.st_mtime_ns, st.st_size)
    hit = _SEEN.get(str(p))
    if hit is None or hit[0] != key:
        ver = str(json.loads(p.read_text(encoding="utf-8")).get("version") or "")
        if not VERSION_RE.match(ver):
            raise KitError(f"{NG.LOCK_REL} names no version")
        hit = _SEEN[str(p)] = (key, ver)
    return hit[1]


def read_lock(repo, rev: str = "HEAD") -> dict:
    r = _git(repo, "show", f"{rev}:{NG.LOCK_REL}")
    if r.returncode != 0:
        raise KitError(f"{NG.LOCK_REL} is not in {rev}: this game was not seeded from the kit "
                       "(or the file was removed)")
    try:
        lock = json.loads(r.stdout.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        raise KitError(f"{NG.LOCK_REL} is not JSON ({e})") from None
    if not isinstance(lock, dict) or not isinstance(lock.get("files"), dict) or \
            not isinstance(lock.get("values"), dict) or not isinstance(lock.get("options"), dict):
        raise KitError(f"{NG.LOCK_REL} lacks files, values or options")
    if not VERSION_RE.match(str(lock.get("version") or "")):
        raise KitError(f"{NG.LOCK_REL}: version {lock.get('version')!r} is not a version")
    o = lock["options"]
    if o.get("studio_sync") not in NG.SYNC_MODES:
        raise KitError(f"{NG.LOCK_REL}: options.studio_sync {o.get('studio_sync')!r} is unknown")
    if not isinstance(lock.get("upgrades", []), list):
        raise KitError(f"{NG.LOCK_REL}: upgrades must be a list")
    pend = lock.get("pending", {})
    if pend is None:
        pend = {}
    if not isinstance(pend, dict):
        raise KitError(f"{NG.LOCK_REL}: pending must be a table")
    for table in (lock["files"], pend):
        for rel, h in table.items():
            if not safe_path(rel) or not isinstance(h, str) or not re.fullmatch(
                    r"[0-9a-f]{64}", h):
                raise KitError(f"{NG.LOCK_REL}: bad file entry {str(rel)[:80]!r}")
    return lock


def safe_path(rel) -> bool:
    """A plain repo-relative path: no control characters or backslashes, no empty, . or ..
    segment, nothing under .git (a lock in a game repo is not trusted)."""
    if not isinstance(rel, str) or not rel or len(rel) > 400 or rel.startswith("/"):
        return False
    if re.search(r'[\x00-\x1f\x7f\\:"]', rel):
        return False
    parts = rel.split("/")
    return all(x not in ("", ".", "..") for x in parts) and \
        not any(x.lower() == ".git" for x in parts)


def read_blobs(repo, rev: str, paths) -> dict:
    """{path: bytes} of the paths present at `rev` (one ls-tree, one cat-file --batch)."""
    paths = sorted(set(paths))
    if not paths:
        return {}
    r = _git(repo, "ls-tree", "-r", "-z", rev)
    _ok(r, "ls-tree")
    want, rows = set(paths), []
    for ent in r.stdout.decode("utf-8", "replace").split("\0"):
        if "\t" in ent:
            meta, path = ent.split("\t", 1)
            parts = meta.split()
            if path in want and len(parts) == 3 and parts[1] == "blob":
                rows.append((path, parts[2]))
    if not rows:
        return {}
    b = _git(repo, "cat-file", "--batch", inp=("\n".join(s for _, s in rows) + "\n").encode())
    _ok(b, "cat-file")
    out, data, pos = {}, b.stdout, 0
    for path, _s in rows:
        nl = data.find(b"\n", pos)
        head = data[pos:nl].split()
        if nl < 0 or len(head) != 3:
            raise KitError(f"git cat-file could not read {path}")
        size = int(head[2])
        out[path] = data[nl + 1:nl + 1 + size]
        pos = nl + 1 + size + 1
    return out


# --------------------------------------------------------------------------- the kit's history

def kit_root(kit_dir: Path = NG.KIT_DIR) -> Optional[Path]:
    """The Foundry checkout holding the kit, when it is the top of a git repo (never an
    enclosing repo the folder happens to sit in)."""
    root = kit_dir.parent.parent
    try:
        r = _git(root, "rev-parse", "--show-toplevel", timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    top = r.stdout.decode("utf-8", "replace").strip()
    same_dir = os.path.normcase(os.path.realpath(top)) == \
        os.path.normcase(os.path.realpath(str(root)))
    return root if same_dir else None


def _sub(kit_dir: Path, rel: str) -> str:
    return (kit_dir / "template" / rel).relative_to(kit_dir.parent.parent).as_posix()


def kit_shipped(rel: str, kit_dir: Path = NG.KIT_DIR) -> bool:
    """The kit ships `rel` now, or shipped it in this Foundry checkout's history. Only such
    paths are ever deleted (a lock in a game repo is not trusted to name what to delete)."""
    if NG.is_cache(rel):
        return False
    if (kit_dir / "template" / rel).is_file():
        return True
    root = kit_root(kit_dir)
    if root is None:
        return False
    try:
        r = _git(root, "--literal-pathspecs", "log", "--format=%H", "-n1", "HEAD", "--",
                 _sub(kit_dir, rel), timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0 and bool(r.stdout.strip())


def find_base(rel: str, h: str, values: dict, keep: dict, files: dict,
              kit_dir: Path = NG.KIT_DIR, versions=()) -> tuple:
    """(data, version): the kit file the game got for `rel` (rendered, so it hashes as `h`),
    from this Foundry checkout's history, and the KIT_VERSION it was rendered with; (None, "")
    when there is no history or no commit renders to `h`."""
    root = kit_root(kit_dir)
    if root is None:
        return None, ""
    try:
        log = _git(root, "--literal-pathspecs", "log", "--format=%H", f"-n{HISTORY_MAX}",
                   "HEAD", "--", _sub(kit_dir, rel), timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None, ""
    if log.returncode != 0:
        return None, ""
    tries = [v for i, v in enumerate(versions) if v and v not in versions[:i]] or \
        [values.get("KIT_VERSION", "")]
    for c in log.stdout.decode().split():
        r = _git(root, "show", f"{c}:{_sub(kit_dir, rel)}", timeout=60)
        if r.returncode != 0:
            continue
        for v in tries:
            try:
                out = NG.render_one(rel, r.stdout, {**values, "KIT_VERSION": v}, keep, files)
            except (NG.SeedError, UnicodeDecodeError):
                break
            if same(lf(out), h) or same(out, h):
                return lf(out), v
            if b"{{KIT_VERSION}}" not in r.stdout:
                break                                   # the version cannot matter here
    return None, ""


def _merge3(cur: bytes, base: bytes, other: bytes) -> Optional[bytes]:
    """git merge-file of the game's file (cur) with the kit's change base -> other; None on a
    conflict or an error."""
    import tempfile
    d = tempfile.mkdtemp(prefix="foundry-kit-merge-")
    try:
        paths = []
        for name, data in (("cur", cur), ("base", base), ("other", other)):
            p_ = os.path.join(d, name)
            with open(p_, "wb") as f:
                f.write(data)
            paths.append(p_)
        r = subprocess.run(["git", "merge-file", "-p", "--quiet", *paths], capture_output=True,
                           timeout=60)
        return r.stdout if r.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None
    finally:
        shutil.rmtree(d, ignore_errors=True)


# --------------------------------------------------------------------------- the plan

_VALUE_RULES = {
    "PROJECT_ID": NG.ID_RE.pattern, "ENV_PREFIX": r"^[A-Z][A-Z0-9_]{0,15}$",
    "STUDIO_SYNC": "^(" + "|".join(NG.SYNC_MODES) + ")$",
}


def check_values(lock: dict, kit_dir: Path) -> dict:
    """The lock's token values, checked as the seed checks them (a value goes into game.toml
    and the project map when a file is taken)."""
    name = str(NG.kit_manifest(kit_dir)["kit"]["name"])
    if str(lock.get("kit") or "") != name:
        raise KitError(f"{NG.LOCK_REL} is for kit {lock.get('kit')!r}, not {name!r}")
    out = {}
    for k, v in lock["values"].items():
        if not isinstance(k, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,40}", k) or \
                not isinstance(v, (str, int)) or isinstance(v, bool):
            raise KitError(f"{NG.LOCK_REL}: bad value {str(k)[:40]!r}")
        v = str(v)
        if re.search(r'["\\\x00-\x1f]', v) or len(v) > 400:
            raise KitError(f"{NG.LOCK_REL}: value {k} holds a quote, backslash or control "
                           "character")
        if (k.endswith("_ID") and k != "PROJECT_ID" or k.endswith("_PORT")) and \
                not re.fullmatch(r"[0-9]+", v):
            raise KitError(f"{NG.LOCK_REL}: value {k} must be a number")
        rule = _VALUE_RULES.get(k)
        if rule and not re.match(rule, v):
            raise KitError(f"{NG.LOCK_REL}: value {k} = {v!r} is not allowed")
        out[k] = v
    return out


def plan(repo, kit_dir: Path = NG.KIT_DIR, rev: str = "HEAD") -> dict:
    """What an upgrade would do. Raises KitError when it cannot (no lock, an older kit than
    the game's, a bad value, a token the lock has no value for)."""
    lock = read_lock(repo, rev)
    new_version = NG.kit_version(kit_dir)
    old_version = str(lock["version"])
    if _vkey(new_version) < _vkey(old_version):
        raise KitError(f"the game is on kit v{old_version}; this Foundry ships v{new_version} "
                       "(older): upgrade Foundry first")
    o = lock["options"]
    values = {**check_values(lock, kit_dir), "KIT_VERSION": new_version}
    try:
        new = {rel: lf(d) for rel, d in NG.render_files(
            values, studio_sync=o["studio_sync"], assets=bool(o.get("assets")),
            rojo_fallback=bool(o.get("rojo_fallback")), kit_dir=kit_dir).items()}
    except NG.SeedError as e:
        raise KitError(f"the new kit cannot be rendered with this game's values ({e}); a newer "
                       "Foundry must say what to fill in") from None
    old = dict(lock["files"])
    pending = dict(lock.get("pending") or {})
    game = read_blobs(repo, rev, set(old) | set(new))
    keep = NG.keep_flags(o["studio_sync"], bool(o.get("assets")), bool(o.get("rojo_fallback")))
    mf = NG.kit_manifest(kit_dir).get("files") or {}
    versions = [old_version] + [str(u.get("from") or "") for u in reversed(
        [u for u in (lock.get("upgrades") or []) if isinstance(u, dict)])]
    p = {"old_version": old_version, "new_version": new_version, "take": {}, "delete": [],
         "note": {}, "drop": [], "edited": [], "left_out": [], "merged": {}, "unpend": [],
         "ignored": [], "unchanged": 0, "lock": lock, "values": values, "options": o}
    for rel in sorted(set(pending) - set(old) - set(new)):
        p["unpend"].append(rel)                          # names nothing the kit or lock has
    for rel in sorted(set(old) | set(new)):
        if rel == NG.LOCK_REL:
            continue                                     # the lock is written, never compared
        oh, nd, gd = old.get(rel), new.get(rel), game.get(rel)
        nh = sha(nd) if nd is not None else None
        if nd is not None and oh and same(nd, oh):
            if rel in pending:
                p["unpend"].append(rel)                  # the kit went back to the base
            else:
                p["unchanged"] += 1
            continue
        if nd is None:                                   # the kit dropped it
            if not kit_shipped(rel, kit_dir):
                p["ignored"].append(rel)                 # not a kit file: never deleted
            elif gd is None:
                p["drop"].append(rel)
            elif same(gd, oh):
                p["delete"].append(rel)
            else:
                p["edited"].append({"path": rel, "why": "dropped", "base": oh, "new": None})
            continue
        if gd is not None and gd == nd:                  # the game already holds it
            p["note"][rel] = nh
            continue
        if oh is None:                                   # a new kit file
            if gd is None:
                p["take"][rel] = nd
            else:
                p["edited"].append({"path": rel, "why": "added", "base": None, "new": nh})
            continue
        if gd is None:
            p["left_out"].append(rel)                    # the game deleted it
            continue
        if same(gd, oh):
            p["take"][rel] = nd
            continue
        e = {"path": rel, "why": "changed", "base": oh, "new": nh}
        e["base_data"], e["base_version"] = find_base(rel, oh, values, keep, mf, kit_dir,
                                                      versions)
        b = e["base_data"]
        if b is not None and e["base_version"] and e["base_version"] != new_version and \
                NG._is_text(b) and NG._is_text(gd) and \
                b.replace(e["base_version"].encode(), new_version.encode()) == nd:
            merged = _merge3(gd, b, nd)                  # only the version line changed
            if merged is not None:
                p["merged"][rel] = (merged, nh)
                continue
        p["edited"].append(e)
    p["new"] = new
    p["game"] = game
    return p


def _vkey(v: str) -> tuple:
    return tuple(int(x) for x in str(v).split(".") if x.isdigit())


def fresh_edits(p: dict) -> list:
    """Edited files not already waiting for this same kit file in an earlier sprint."""
    pend = p["lock"].get("pending") or {}
    return [e for e in p["edited"] if e["why"] == "dropped" or pend.get(e["path"]) != e["new"]]


def changes(p: dict) -> int:
    return (len(p["take"]) + len(p["delete"]) + len(p["note"]) + len(p["drop"])
            + len(p["merged"]) + len(p["unpend"]) + len(fresh_edits(p)))


# --------------------------------------------------------------------------- the branch

def sprint_id(version: str) -> str:
    return f"KIT-{version}"


def new_lock(p: dict, branch: str) -> dict:
    lock = json.loads(json.dumps(p["lock"]))
    files = dict(lock["files"])
    pending = dict(lock.get("pending") or {})
    for rel, data in p["take"].items():
        files[rel] = sha(data)
        pending.pop(rel, None)
    for rel, h in p["note"].items():
        files[rel] = h
        pending.pop(rel, None)
    for rel, (_data, h) in p["merged"].items():
        files[rel] = h                              # the kit file is now the base
        pending.pop(rel, None)
    for rel in p["delete"] + p["drop"] + p["unpend"]:
        if rel not in p["unpend"]:
            files.pop(rel, None)
        pending.pop(rel, None)
    for rel in p["left_out"] + p["ignored"]:   # kept in files; never pending
        pending.pop(rel, None)
    for e in p["edited"]:
        if e["why"] == "dropped":
            files.pop(e["path"], None)              # the game keeps its own copy
            pending.pop(e["path"], None)
        else:
            pending[e["path"]] = e["new"]           # files[...] stays the base of the merge
    lock["version"] = p["new_version"]
    lock["files"] = dict(sorted(files.items()))
    lock["pending"] = dict(sorted(pending.items()))
    hist = list(lock.get("upgrades") or [])[-49:]
    hist.append({"from": p["old_version"], "to": p["new_version"], "branch": branch,
                 "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
    lock["upgrades"] = hist
    return lock


def notes(p: dict, kit_dir: Path = NG.KIT_DIR) -> str:
    """docs/progress/KIT-<version>_UPGRADE.md: each edited file and the kit's own change."""
    sid = sprint_id(p["new_version"])
    out = [f"# {sid}: kit upgrade v{p['old_version']} -> v{p['new_version']}\n\n",
           "The kit changed these files, and this game had edited them, so `kit upgrade` did "
           "not replace them. For each one, bring the kit's change into the game's version and "
           "keep the game's own edits. Below each file is the kit's change (a diff from the kit "
           "file the game was seeded or last upgraded with, to the new one), or the whole new "
           "kit file when that older file is not known.\n\n",
           f"When a file is done, set its hash under `files` in `{NG.LOCK_REL}` to the hash "
           "given below, and remove the file from `pending` if `pending` holds that same hash. "
           "The next `kit upgrade` then diffs from this kit version. If an earlier KIT sprint "
           "still lists one of these files, this sprint replaces it for that file.\n\n"]
    size = sum(len(x) for x in out)
    for e in p["edited"]:
        rel = e["path"]
        head = f"## `{rel}`\n\n"
        if e["new"]:
            head += f"Hash when done: `{e['new']}`\n\n"
        if e["why"] == "dropped":
            body = ("The kit no longer ships this file. The game keeps its own copy; delete it "
                    "if nothing here uses it any more.\n\n")
        elif e["why"] == "added":
            body = ("The kit added this file, and the game already has its own file at this "
                    "path. The kit's file:\n\n" + _fence(p["new"][rel]))
        else:
            base = e.get("base_data")
            if base is None:
                body = ("The older kit file is not known here. The new kit file:\n\n"
                        + _fence(p["new"][rel]))
            elif not (NG._is_text(base) and NG._is_text(p["new"][rel])):
                body = "A binary file: take the new kit file from the kit by hand.\n\n"
            else:
                d = "".join(difflib.unified_diff(
                    base.decode("utf-8").splitlines(keepends=True),
                    p["new"][rel].decode("utf-8").splitlines(keepends=True),
                    f"kit v{e.get('base_version') or p['old_version']}/{rel}",
                    f"kit v{p['new_version']}/{rel}"))
                body = "The kit's change:\n\n" + _fence(d.encode("utf-8"), "diff")
        if size + len(head) + len(body) > NOTES_MAX:
            out.append(head + "(no room left in this file: see the kit)\n\n")
            continue
        out += [head, body]
        size += len(head) + len(body)
    return "".join(out)


def _fence(data: bytes, lang: str = "") -> str:
    """A fenced block, cut to FILE_DIFF_MAX first (the fence always closes)."""
    if not NG._is_text(data):
        return "(a binary file)\n\n"
    t = data.decode("utf-8")
    cut = len(t) > FILE_DIFF_MAX
    if cut:
        t = t[:FILE_DIFF_MAX]
        t = t[:t.rfind("\n") + 1] if "\n" in t else t
    ticks = "```"
    while ticks in t:
        ticks += "`"
    return (f"{ticks}{lang}\n{t}{'' if t.endswith(chr(10)) else chr(10)}{ticks}\n\n"
            + ("(cut: the rest is in the kit)\n\n" if cut else ""))


def _sprint_block(p: dict) -> str:
    sid = sprint_id(p["new_version"])
    paths = [e["path"] for e in p["edited"]]
    deliv = " · ".join(f"`{x}`" for x in paths[:60]) + (" · ..." if len(paths) > 60 else "")
    return (f"\n### {sid} — Kit upgrade v{p['old_version']} -> v{p['new_version']}: kit changes "
            "in files this game edited\n"
            "**Tier:** A · **Depends on:** none · **Regression:** full\n"
            f"**Read first:** `docs/progress/{sid}_UPGRADE.md`; `docs/rules/GAME_RULES.md`.\n"
            f"**Deliverables:** {deliv} · `{NG.LOCK_REL}`\n"
            "**Spec:** bring each kit change listed in the upgrade notes into this game's "
            "version of the file, keeping the game's own edits; then set each finished file's "
            f"hash under `files` in `{NG.LOCK_REL}` to the hash the notes give, and remove it "
            "from `pending` when `pending` holds that same hash. It replaces an earlier KIT "
            "sprint for any file both list.\n"
            "**Acceptance:** every listed file holds the kit's change and the game's edits · "
            f"each listed file's hash under `files` in `{NG.LOCK_REL}` is the one the notes "
            "give · the full regression passes\n")


def _order_row(p: dict) -> str:
    sid = sprint_id(p["new_version"])
    return (f"| {sid} | main | NOT STARTED — kit upgrade v{p['old_version']} -> "
            f"v{p['new_version']}: {len(p['edited'])} kit changes in files this game edited | "
            f"`kit upgrade` left them for a sprint |\n")


def _has_sprint(data: bytes, sid: str) -> bool:
    t = data.decode("utf-8", "replace")
    s = re.escape(sid)
    return bool(re.search(rf"^###\s+{s}(?=\s|$)", t, re.M) or
                re.search(rf"^\|\s*\**{s}\**\s*\|", t, re.M))


def _append(data: bytes, text: str) -> bytes:
    """The text added at the end; the bytes before it unchanged."""
    if data and not data.endswith(b"\n"):
        data += b"\n"
    return data + text.encode("utf-8")


def _insert_row(data: bytes, row: str) -> bytes:
    """The row after the last row of the table under the "Order" heading (docs/MASTER_ORDER.md
    has "## 2. Order"); at the end when there is no such table."""
    lines = data.split(b"\n")
    for start, l in enumerate(lines):
        if not re.match(rb"^#{1,6}\s.*\bOrder\b", l):
            continue
        last, seen = None, False
        for i in range(start + 1, len(lines)):
            x = lines[i].strip()
            if x.startswith(b"|"):
                last, seen = i, True
            elif seen or x.startswith(b"#"):
                break
        if last is not None:
            lines.insert(last + 1, row.rstrip("\n").encode("utf-8"))
            return b"\n".join(lines)
    return _append(data, row)


def branch_files(p: dict, branch: str, kit_dir: Path = NG.KIT_DIR) -> tuple:
    """({path: bytes} to write, [paths to delete], [what could not be added])."""
    write = dict(p["take"])
    for rel, (data, _h) in p["merged"].items():
        write[rel] = data
    missing = []
    if p["edited"]:
        sid = sprint_id(p["new_version"])
        write[f"docs/progress/{sid}_UPGRADE.md"] = notes(p, kit_dir).encode("utf-8")
        for rel, text, put in (("docs/SPRINTS.md", _sprint_block(p), _append),
                               ("docs/MASTER_ORDER.md", _order_row(p), _insert_row)):
            cur = write.get(rel, p["game"].get(rel))
            if cur is None:
                missing.append(rel)
            elif not _has_sprint(cur, sid):              # never twice (a second run)
                write[rel] = put(cur, text)
    write[NG.LOCK_REL] = (json.dumps(new_lock(p, branch), indent=1) + "\n").encode("utf-8")
    return write, list(p["delete"]), missing


def unlanded(repo, base: str, p: dict) -> list:
    """Earlier upgrade branches to this version that have not landed. The prep queue lands a
    branch as a patch (a new commit), so "landed" is: named in HEAD's lock history, or every
    commit of it already on HEAD by content (git cherry)."""
    landed = {str(u.get("branch") or "") for u in p["lock"].get("upgrades") or []
              if isinstance(u, dict)}
    r = _git(repo, "for-each-ref", "--format=%(refname:short)",
             f"refs/heads/{BRANCH_PREFIX}{p['new_version']}-*")
    out = []
    for ref in _ok(r, "for-each-ref").split():
        if ref in landed or _git(repo, "merge-base", "--is-ancestor", ref, base).returncode == 0:
            continue
        ch = _git(repo, "cherry", base, ref)
        if ch.returncode == 0 and not any(l.startswith("+")
                                          for l in ch.stdout.decode().splitlines()):
            continue
        out.append(ref)
    return out


def new_branch(version: str) -> str:
    return f"{BRANCH_PREFIX}{version}-{uuid.uuid4().hex[:8]}"


def commit(repo, write: dict, delete: list, message: str, body: str, branch: str,
           base: str) -> str:
    """The commit's sha: `branch` on top of `base` (the HEAD the plan read), written with
    plumbing (a temporary index, NUL-separated records), so the working tree, the index and
    HEAD are untouched. The branch must not exist yet."""
    for path in list(write) + list(delete):
        if not safe_path(path):
            raise KitError(f"refused path {path[:80]!r}")
    gd = Path(_ok(_git(repo, "rev-parse", "--absolute-git-dir"), "rev-parse"))
    work = gd / f"foundry-kit-{uuid.uuid4().hex[:8]}"
    work.mkdir()
    env = {**os.environ, "GIT_INDEX_FILE": str(work / "index")}
    try:
        _ok(_git(repo, "read-tree", base, env=env), "read-tree")
        paths = sorted(write)
        tmp = []
        for k, path in enumerate(paths):
            t = work / f"{k}.blob"
            t.write_bytes(write[path])
            tmp.append(str(t))
        shas = _ok(_git(repo, "hash-object", "-w", "--no-filters", "--stdin-paths",
                        inp=("\n".join(tmp) + "\n").encode("utf-8")), "hash-object").split()
        if len(shas) != len(paths):
            raise KitError("git hash-object returned the wrong number of hashes")
        modes = _modes(repo, base, paths)
        info = "".join(f"{modes.get(p, '100644')} {h}\t{p}\0" for h, p in zip(shas, paths))
        zero = "0" * (64 if _git(repo, "rev-parse", "--show-object-format").stdout.strip()
                      == b"sha256" else 40)
        info += "".join(f"0 {zero}\t{p}\0" for p in delete)
        _ok(_git(repo, "update-index", "-z", "--add", "--index-info", env=env,
                 inp=info.encode("utf-8")), "update-index")
        tree = _ok(_git(repo, "write-tree", env=env), "write-tree")
        sha_ = _ok(_git(repo, "-c", "user.name=Foundry", "-c", "user.email=foundry@localhost",
                        "commit-tree", tree, "-p", base, "-m", message, "-m", body),
                   "commit-tree")
        _ok(_git(repo, "update-ref", f"refs/heads/{branch}", sha_, ""), "update-ref")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return sha_


def _modes(repo, rev: str, paths) -> dict:
    """Existing files keep their mode (an executable hook stays executable). One ls-tree of
    the whole tree, filtered (no path list on the command line)."""
    want = set(paths)
    r = _git(repo, "ls-tree", "-r", "-z", rev)
    out = {}
    if r.returncode == 0:
        for ent in r.stdout.decode("utf-8", "replace").split("\0"):
            if "\t" in ent:
                meta, path = ent.split("\t", 1)
                mode = meta.split()[0]
                if path in want and mode in ("100644", "100755"):
                    out[path] = mode
    return out


# --------------------------------------------------------------------------- the command

def add_parser(sub) -> None:
    k = sub.add_parser("kit", help="kit upkeep for a game seeded from the Roblox kit: status, "
                                   "upgrade (v0.181.334)")
    ks = k.add_subparsers(dest="kitcmd", required=True)
    for name, h in (("status", "the game's kit version, Foundry's, and what an upgrade would "
                               "do (nothing is written)"),
                    ("upgrade", "a branch with the kit files the game never edited, and a "
                                "sprint for the ones it did; queued as a Repo change with "
                                "--queue")):
        x = ks.add_parser(name, help=h)
        x.add_argument("--repo", required=True, help="the game's checkout (the coordinator's)")
        x.add_argument("--kit-dir", default="", help=argparse_suppress())
        if name == "upgrade":
            x.add_argument("--queue", default="", metavar="PROJECT",
                           help="queue the branch as a Repo change of this project (the "
                                "coordinator lands it at a safe point)")
            x.add_argument("--by", default="operator")


def argparse_suppress():
    import argparse
    return argparse.SUPPRESS


def report(p: dict, out=print) -> None:
    out(f"kit v{p['old_version']} -> v{p['new_version']}: {len(p['take'])} to take, "
        f"{len(p['delete'])} to delete, {len(p['merged'])} merged, {len(p['edited'])} edited by "
        f"the game (a sprint), {len(p['left_out'])} the game deleted, {len(p['ignored'])} "
        f"ignored, {p['unchanged']} unchanged")
    for rel in sorted(p["take"]):
        out(f"TAKE    {rel}" + ("" if rel in p["game"] else " (new)"))
    for rel in p["delete"]:
        out(f"DELETE  {rel}")
    for rel in sorted(p["merged"]):
        out(f"MERGED  {rel} (only the kit version line changed; the game's edits kept)")
    for e in p["edited"]:
        out(f"SPRINT  {e['path']} ({e['why']})")
    for rel in p["left_out"]:
        out(f"LEFT    {rel} (the game deleted it)")
    for rel in p["ignored"]:
        out(f"IGNORED {rel} (in the lock, but not a file the kit ships or shipped)")
    pend = sorted((p["lock"].get("pending") or {}).keys())
    if pend:
        out(f"PENDING {len(pend)} file(s) still wait for an earlier kit sprint: "
            + ", ".join(pend[:20]))


def run(a, out=print, queue=None) -> int:
    """Exit 0 done (or nothing to do), 2 not done (the reason printed). `queue(branch, message,
    body)` queues the branch as a Repo change (the CLI passes it with --queue)."""
    repo = os.path.abspath(a.repo)
    kit_dir = Path(a.kit_dir) if getattr(a, "kit_dir", "") else NG.KIT_DIR
    try:
        top = _git(repo, "rev-parse", "--show-toplevel")
        if top.returncode != 0 or os.path.normcase(os.path.realpath(
                top.stdout.decode("utf-8", "replace").strip())) != \
                os.path.normcase(os.path.realpath(repo)):
            raise KitError(f"{repo} is not the top folder of a git checkout")
        if not has_head(repo):
            raise KitError(f"{repo} has no commits")
        cur = _git(repo, "symbolic-ref", "-q", "--short", "HEAD").stdout.decode("utf-8", "replace").strip()
        if cur.startswith("merge-check/"):       # a branch from here would carry unmerged work
            raise KitError(f"the merge of track {cur.partition('/')[2]} is being tested in {repo}; "
                           "try again when it ended")
        base = _ok(_git(repo, "rev-parse", "--verify", "HEAD^{commit}"), "rev-parse")
        p = plan(repo, kit_dir, base)
    except (KitError, OSError, subprocess.TimeoutExpired) as e:
        out(f"KIT NOT DONE: {e}")
        return 2
    report(p, out)
    if a.kitcmd == "status":
        return 0
    if not changes(p) and p["old_version"] == p["new_version"]:
        waiting = len(p["edited"])
        out("KIT UP TO DATE: nothing to change" + (
            f" ({waiting} file(s) wait for sprint {sprint_id(p['new_version'])})"
            if waiting else ""))
        return 0
    msg = f"kit: upgrade v{p['old_version']} -> v{p['new_version']}"
    body = (f"`python -m foundry_coordinator kit upgrade`: {len(p['take'])} kit files taken, "
            f"{len(p['merged'])} merged (version line), {len(p['delete'])} deleted"
            + (f"; {len(p['edited'])} files this game edited go to sprint "
               f"{sprint_id(p['new_version'])}" if p["edited"] else "") + ".")
    try:
        for ref in unlanded(repo, base, p):
            out(f"NOTE    an earlier upgrade branch {ref} has not landed: remove its Repo "
                "change (Automation -> Repo changes) so only the new one lands")
        branch = new_branch(p["new_version"])
        write, delete, missing = branch_files(p, branch, kit_dir)
        sha_ = commit(repo, write, delete, msg, body, branch, base)
    except (KitError, OSError, subprocess.TimeoutExpired, UnicodeDecodeError) as e:
        out(f"KIT NOT DONE: {e}")
        return 2
    for rel in missing:
        out(f"NOTE    {rel} is not in the game: add the sprint {sprint_id(p['new_version'])} "
            "there by hand")
    out(f"KIT BRANCH {branch} {sha_[:12]} on {base[:12]} (nothing pushed; the working tree is "
        "untouched)")
    if queue is None:
        out("Queue it as a Repo change (it lands at a safe point, through the game's hooks):")
        out(f"  python -m foundry_coordinator prep add <project> --kind branch --source {branch} "
            f"-m \"{msg}\"")
        return 0
    try:
        eid = queue(branch, msg, body)
    except Exception as e:                       # noqa: BLE001 (the branch stays; say how)
        out(f"KIT QUEUE FAILED: {e}; the branch {branch} stays: queue it with prep add")
        return 2
    out(f"KIT QUEUED as Repo change {eid}: it lands at the coordinator's next safe point")
    return 0
