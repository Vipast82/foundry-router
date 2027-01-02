"""The router's databases and settings around an update (v0.181.404, docs/ROUTER_UPDATE.md).

    python -m foundry_router.update_copy check     does this image hold everything the router needs?
    python -m foundry_router.update_copy plan      is there room for a copy? (the router may run)
    python -m foundry_router.update_copy save      /data and /config -> /keep
    python -m foundry_router.update_copy limits [VERSION]    without a copy: only note the usage stops and limits
    python -m foundry_router.update_copy restore [VERSION]   /keep -> /data and /config

The update helper (install/router-update.sh) runs these in a container of their own while the
router is stopped, as the router's own user, without network. So nothing on the router's machine
is read or written as root through a name that the router could have made a link: the container
sees these three folders and nothing else, and the router itself never has /keep.

The copy holds the databases that lie directly in /data and the files of /config. A database is
copied without its empty pages (VACUUM INTO) when every row keeps its number, else as it is.
Everything below /data in folders (the capture store, the training data, media, backups) is not in
it, and `save` says so.

`limits.json` in /data/update carries the usage stops, the owner's cutoffs and the limits over an
update and over a going back: the next start keeps the stricter of both (usage_stop.keep_limits).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import stat
import sys
from pathlib import Path
from typing import Optional

DB = (".sqlite", ".sqlite3", ".db")
SIDE = ("-wal", "-shm", "-journal")
SPARE = 1 << 30                        # what stays free beside the copy
MAIN = "foundry.sqlite"
MANIFEST = "manifest.json"
LIMITS = "limits.json"


class CopyError(Exception):
    def __init__(self, message: str, code: str = "failed", **facts):
        super().__init__(message)
        self.code, self.facts = code, facts


def _regular(p: Path) -> bool:
    """A file of its own: no link, device or pipe."""
    try:
        return stat.S_ISREG(os.lstat(p).st_mode)
    except OSError:
        return False


def _uri(p: Path) -> str:
    return Path(p).absolute().as_uri() + "?mode=ro"


def databases(data: Path) -> list:
    return sorted(p for p in data.iterdir() if p.suffix in DB and _regular(p))


def settings(config: Path) -> list:
    out = []
    for folder, dirs, files in os.walk(config, followlinks=False):
        dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(folder, d))]
        out += [p for f in files if _regular(p := Path(folder, f))]
    return sorted(out)


def _other_kind(con) -> str:
    """The first table whose rows SQLite does not keep in ordinary tables that can be looked at. A full-text
    table does: its own tables beside it, which carry their numbers with them, are checked like all others."""
    for name, sql in con.execute("SELECT name, sql FROM sqlite_master WHERE type='table' ORDER BY name").fetchall():
        if re.match(r"\s*CREATE\s+VIRTUAL\s", str(sql), re.I) and not re.search(r"\sUSING\s+fts5\b", str(sql), re.I):
            return name
    return ""


def compact_size(p: Path) -> int:
    """How large the copy of this database gets: without its empty pages, or the file's size when it is
    copied whole."""
    try:
        con = sqlite3.connect(_uri(p), uri=True)
        try:
            if _other_kind(con):
                return p.stat().st_size
            one = lambda q: con.execute(q).fetchone()[0]                   # noqa: E731
            n = (one("PRAGMA page_count") - one("PRAGMA freelist_count")) * one("PRAGMA page_size")
        finally:
            con.close()
        return n
    except sqlite3.Error:
        return p.stat().st_size


def plan(data: Path, config: Path) -> dict:
    """What a copy would hold and how much room it takes. The router's page shows it."""
    files = [{"name": p.name, "bytes": p.stat().st_size, "need": compact_size(p)} for p in databases(data)]
    conf = sum(p.stat().st_size for p in settings(config))
    return {"files": files, "config_bytes": conf, "need": sum(f["need"] for f in files) + conf,
            "spare": SPARE, "left_out": left_out(data)}


def _can(data: Path, config: Path, keep: Path) -> None:
    """Said while the router still runs: may this user read all of it and write where it has to?"""
    for p in databases(data) + settings(config):
        try:
            os.close(os.open(p, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)))
        except OSError as e:
            raise CopyError(f"{p.name} cannot be read for the copy ({e.strerror})") from e
    for folder in (keep, data):
        try:
            _write(folder / ".update-try", "")
            (folder / ".update-try").unlink()
        except OSError as e:
            raise CopyError(f"the copy's user cannot write in {folder} ({e.strerror})") from e


def _kept_bytes(keep: Path) -> int:
    return sum(p.stat().st_size for n in ("data", "config", "new") for p in (keep / n).rglob("*") if _regular(p))


def left_out(data: Path) -> list:
    """The folders of /data, which are not in the copy."""
    return sorted(p.name for p in data.iterdir() if p.is_dir() and not p.is_symlink() and p.name != "update")


def _numbers(con) -> dict:
    """Per table whose row numbers SQLite makes up itself: how many rows, and their numbers."""
    out = {}
    if _other_kind(con):
        raise CopyError(f"{_other_kind(con)} is a table of another kind", "plain")
    for name, sql in con.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall():
        if re.match(r"\s*CREATE\s+VIRTUAL\s", str(sql), re.I):
            continue
        q = '"' + name.replace('"', '""') + '"'
        cols = con.execute(f"PRAGMA table_info({q})").fetchall()
        pk = [c for c in cols if c[5]]
        if (len(pk) == 1 and str(pk[0][2]).upper() == "INTEGER") or "WITHOUT ROWID" in str(sql).upper():
            continue
        out[name] = con.execute(
            f"SELECT COUNT(*), MIN(rowid), MAX(rowid), TOTAL(rowid), TOTAL((rowid % 1000003) * (rowid % 1009)) "
            f"FROM {q}").fetchone()
    return out


def _compact(src: Path, dst: Path) -> bool:
    """Copy without the empty pages. False (and no file) when a row would get another number."""
    try:
        con = sqlite3.connect(_uri(src), uri=True, isolation_level=None)
        try:
            before = _numbers(con)
            con.execute("VACUUM INTO ?", (str(dst),))
        finally:
            con.close()
        con = sqlite3.connect(_uri(dst), uri=True)
        try:
            same = _numbers(con) == before
        finally:
            con.close()
    except (sqlite3.Error, CopyError):
        same = False
    if not same:
        for s in ("", *SIDE):
            Path(str(dst) + s).unlink(missing_ok=True)
    return same


def _plain(src: Path, dst: Path) -> None:
    """The database as it is, with what its log still holds."""
    try:
        a = sqlite3.connect(_uri(src), uri=True)
        try:
            b = sqlite3.connect(str(dst))
            try:
                a.backup(b)
            finally:
                b.close()
        finally:
            a.close()
    except sqlite3.DatabaseError:                    # no database, or a damaged one: byte by byte
        dst.unlink(missing_ok=True)
        _bytes(src, dst)
        for s in SIDE:
            if _regular(Path(str(src) + s)):
                _bytes(Path(str(src) + s), Path(str(dst) + s))


def _bytes(src: Path, dst: Path) -> None:
    nofollow = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    a = os.open(src, os.O_RDONLY | nofollow)
    with os.fdopen(a, "rb") as f:
        b = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow, 0o600)
        with os.fdopen(b, "wb") as g:
            shutil.copyfileobj(f, g, 1 << 20)
            g.flush()
            os.fsync(g.fileno())


def _sync_folder(p: Path) -> None:
    if os.name != "nt":
        f = os.open(p, os.O_RDONLY)
        try:
            os.fsync(f)
        finally:
            os.close(f)


def _sync(p: Path) -> None:
    f = os.open(p, os.O_RDWR | getattr(os, "O_BINARY", 0))
    try:
        os.fsync(f)
    finally:
        os.close(f)


def _room(keep: Path, need: int) -> None:
    free = shutil.disk_usage(keep).free
    if free < need + SPARE:
        raise CopyError(f"no room for the copy: it needs {need + SPARE} bytes and {free} are free",
                        "no_room", need=need + SPARE, free=free, missing=need + SPARE - free)


def save(data: Path, config: Path, keep: Path, version: str = "") -> dict:
    """Copy the databases and settings. The manifest comes last: with it, the copy is whole. The
    copy of the update before stays until then, when there is room for both."""
    todo = plan(data, config)
    home, keep = keep, keep / "new"
    if keep.exists():
        shutil.rmtree(keep)
    if shutil.disk_usage(home).free < todo["need"] + SPARE:
        _drop(home)
    _room(home, todo["need"])
    keep.mkdir(mode=0o700)
    (keep / "data").mkdir(mode=0o700)
    (keep / "config").mkdir(mode=0o700)
    files = []
    for p in databases(data):
        dst, how = keep / "data" / p.name, "compact"
        if not _compact(p, dst):
            _room(keep, p.stat().st_size)
            _plain(p, dst)
            how = "whole"
        _sync(dst)
        files.append({"name": p.name, "bytes": dst.stat().st_size, "was": p.stat().st_size, "how": how,
                      "mode": stat.S_IMODE(p.stat().st_mode),
                      "side": [s for s in SIDE if Path(str(dst) + s).exists()]})
    conf = []
    for p in settings(config):
        rel = p.relative_to(config)
        (keep / "config" / rel).parent.mkdir(parents=True, exist_ok=True)
        _bytes(p, keep / "config" / rel)
        conf.append({"name": rel.as_posix(), "mode": stat.S_IMODE(p.stat().st_mode)})
    write_limits(data, limits_of(data, config, version))
    out = {"version": version, "files": files, "config": conf, "left_out": todo["left_out"]}
    _drop(home)
    for name in ("data", "config"):
        os.replace(keep / name, home / name)
    _write(home / MANIFEST, json.dumps(out))
    _sync_folder(home)
    keep.rmdir()
    return out


def _drop(home: Path) -> None:
    (home / MANIFEST).unlink(missing_ok=True)        # from here on the older copy counts no more
    for name in ("data", "config"):
        if (home / name).exists():
            shutil.rmtree(home / name)


def _write(p: Path, text: str) -> None:
    tmp = p.with_name(p.name + ".new")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, p)


def _put_back(src: Path, dst: Path, f: dict) -> None:
    """One database. The one that is there goes only when the other lies whole beside it, unless
    the disk has no room for both."""
    tmp = Path(str(dst) + ".back")
    tmp.unlink(missing_ok=True)
    if shutil.disk_usage(dst.parent).free < f["bytes"] + (64 << 20):
        for s in (*SIDE, ""):
            Path(str(dst) + s).unlink(missing_ok=True)
    try:
        _bytes(src, tmp)
        os.chmod(tmp, f["mode"])
    except OSError:
        tmp.unlink(missing_ok=True)                  # (it would only keep a full disk full)
        raise
    for s in SIDE:                                   # (a log of the other database must not meet this one)
        Path(str(dst) + s).unlink(missing_ok=True)
    os.replace(tmp, dst)
    for s in f["side"]:
        _bytes(Path(str(src) + s), Path(str(dst) + s))
    _sync_folder(dst.parent)


def restore(data: Path, config: Path, keep: Path, version: str = "") -> dict:
    """Put the copy back. Can be run again after it was broken off: the copy is only read."""
    try:
        m = json.loads((keep / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise CopyError(f"there is no whole copy to put back ({type(e).__name__})", "no_copy") from e
    if version and m["version"] != version:
        raise CopyError(f"the copy is of v{m['version']} and not of v{version}", "no_copy")
    # what the version that failed had stopped or limited stays (read before its files go)
    now, had = limits_of(data, config), limits_of(keep / "data", keep / "config", m["version"])
    write_limits(data, _one_limit(merge(merge(had, now), read_limits(data)), m["version"]))
    from . import access_kept                        # v0.181.426: and what users were given
    if not (keep / "config" / "config.yaml").exists() or not _regular(data / MAIN):
        given = None
    else:
        given = access_kept.read(data / MAIN, config / "config.yaml")
        if not access_kept.noted(data):              # (broken off and run again: noted already)
            access_kept.note(data, given and {**given, "went_back": True})
    for f in m["files"]:
        _put_back(keep / "data" / f["name"], data / f["name"], f)
    for f in m["config"]:
        src, dst = keep / "config" / f["name"], config / f["name"]
        if _regular(dst) and dst.read_bytes() == src.read_bytes():
            continue                                 # (also one the router may only read)
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(dst.name + ".back")
        tmp.unlink(missing_ok=True)
        _bytes(src, tmp)
        os.chmod(tmp, f["mode"])
        os.replace(tmp, dst)
    # a connection that became somebody's own since is an ordinary one for the version before: it is off
    off = access_kept.off_in_file(config / "config.yaml", *access_kept.noted(data)[:1]) if given else []
    return {**m, "off": off, **(access_kept.users_back(data / MAIN, *access_kept.noted(data)[:1]) if given else {"users": []})}


def _short(m: dict) -> dict:
    """For the page: what the copy holds, without a list of every settings file."""
    return {**m, "files": [{k: f[k] for k in ("name", "bytes", "was", "how")} for f in m["files"][:50]],
            "config": len(m["config"]), "left_out": m["left_out"][:50]}


# ------------------------------------------------------------------ the usage stops and limits

GPT_SINCE = (0, 181, 412)              # a version before it has one pace limit for Claude and ChatGPT


def _knows_gpt(version: str) -> bool:
    return tuple(int(n) for n in re.findall(r"\d+", str(version))[:3]) >= GPT_SINCE


def _one_limit(limits: dict, version: str) -> dict:
    """For a version that knows only one limit for both: the stricter of the two, so that ChatGPT
    gets no more there than it had here."""
    from .usage_stop import GPT_LIMITS, gpt_limit
    g = limits.get("usage_guard")
    if not g or _knows_gpt(version):
        return limits
    out = {k: v for k, v in g.items() if k not in GPT_LIMITS}
    for k, claude in GPT_LIMITS.items():
        if out.get(claude) is not None:
            out[claude] = min(out[claude], gpt_limit(g, k))
    return {**limits, "usage_guard": out}


def limits_of(data: Path, config: Path, version: str = "") -> dict:
    """The usage stops, the owner's cutoffs and the limits as these files have them. `version` = the
    one that ran with them: what it did not know was not in force."""
    from .usage_stop import read_kept
    out: dict = {"rows": [list(r) for r in read_kept(data / MAIN)] if _regular(data / MAIN) else []}
    try:
        import yaml
        from .config import AppConfig, _expand_env, migrate_raw, only_known
        from .usage_stop import plan_cutoffs
        raw = only_known(yaml.safe_load((config / "config.yaml").read_text(encoding="utf-8")) or {})
        cfg = AppConfig.model_validate(_expand_env(migrate_raw(raw)[0]))
        out["usage_guard"] = cfg.usage_guard.model_dump()
        if version and not _knows_gpt(version):
            from .usage_stop import GPT_LIMITS
            for k in GPT_LIMITS:
                out["usage_guard"].pop(k)
        out["cutoffs"] = plan_cutoffs(cfg)
        out["paid"] = cfg.backend_pool.paid_may_take_over        # (connections.py)
    except Exception:                                            # noqa: BLE001
        pass                                         # no settings yet, or not readable: no limits known
    return out


def merge(a: dict, b: dict) -> dict:
    """The stricter of two: every stop of either, the lower cutoffs, the tighter limits."""
    from .claude_accounts import join_rows
    from .usage_stop import _known, by_cache, stricter, tighter_own
    if not b or not a:
        return a or b or {}
    rows = {k: v for k, v in b.get("rows") or []}
    cache = {k.partition(":")[2] for x in (a, b) for k, v in x.get("rows") or []
             if k.startswith(("stop:", "allow:")) and by_cache(_known(v))}
    for k, v in a.get("rows") or []:
        if k.startswith("cut:") and k in rows:
            v = _lower(v, rows[k])
        elif k.startswith("lim:") and k in rows:
            v = tighter_own(v, rows[k])
        elif k.startswith("stop:") and k in rows:        # v0.181.425: every account stopped in either
            v = join_rows(k, rows[k], v)
        elif k.startswith("pair:") and k in rows and not _known(rows[k]).get("different"):
            v = rows[k]                                  # one subscription when either says so
        rows[k] = v
    stopped = {k[5:] for k in rows if k.startswith("stop:")}
    rows = {k: v for k, v in rows.items() if not (
        k.startswith(("allow:", "allow_by:")) and k.partition(":")[2] in stopped)}
    for p in cache & stopped:            # whichever of the two rows stayed: it needs the long way
        if _known(rows["stop:" + p]):
            rows["stop:" + p] = json.dumps({**_known(rows["stop:" + p]), "unchecked": True})
    out = {"rows": [[k, v] for k, v in rows.items()]}
    x, y = a.get("usage_guard"), b.get("usage_guard")
    if x or y:
        out["usage_guard"] = stricter(x, y) if x and y else (x or y)
    if "paid" in a or "paid" in b:
        out["paid"] = all(x["paid"] is True for x in (a, b) if "paid" in x)
    c, d = a.get("cutoffs") or {}, b.get("cutoffs") or {}
    if c or d:
        out["cutoffs"] = {n: min(v for v in (c.get(n), d.get(n)) if v is not None) for n in {**c, **d}}
    return out


def _lower(a: str, b: str) -> str:
    try:
        x, y = json.loads(a), json.loads(b)
        return a if float(x.get("ok") or 0) <= float(y.get("ok") or 0) else b
    except (ValueError, TypeError, AttributeError):
        return a


def write_limits(data: Path, limits: dict) -> None:
    folder = data / "update"
    if folder.is_symlink():
        folder.unlink()
    folder.mkdir(mode=0o700, exist_ok=True)
    _write(folder / LIMITS, json.dumps(limits))


def read_limits(data: Path) -> dict:
    try:
        v = json.loads((data / "update" / LIMITS).read_text(encoding="utf-8"))
        return v if isinstance(v, dict) else {}
    except (OSError, ValueError):
        return {}


# ------------------------------------------------------------------ is this image whole?

def check() -> str:
    """Load every module of the router and start it once on an empty folder. Returns the version."""
    import importlib
    import pkgutil
    import tempfile
    from . import __path__ as here
    from . import __version__
    for m in pkgutil.walk_packages(here, "foundry_router."):
        if not m.name.endswith("__main__"):
            importlib.import_module(m.name)
    for name in ("foundry_platform.sshsig", "foundry_coordinator.newgame", "foundry_automation.schema"):
        importlib.import_module(name)
    os.environ["FOUNDRY_DISABLE_BACKGROUND"] = "1"
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        from fastapi.testclient import TestClient
        from .main import create_app
        os.environ["FOUNDRY_DATA_DIR"] = tmp
        app = create_app(Path(tmp) / "config.yaml", Path(tmp) / MAIN)
        with TestClient(app) as c:
            got = c.get("/health").json().get("version")
        if got != __version__:
            raise CopyError(f"it answers as {got!r} and not as {__version__}")
    return __version__


def main(argv: Optional[list] = None, data: str = "/data", config: str = "/config", keep: str = "/keep") -> int:
    args = sys.argv[1:] if argv is None else argv
    from . import __version__
    d, c, k = Path(data), Path(config), Path(keep)
    try:
        if args == ["check"]:
            out: dict = {"version": check()}
        elif args == ["plan"]:
            _can(d, c, k)
            out = plan(d, c)
            _room(k, out["need"] - _kept_bytes(k))
        elif args[:1] == ["save"] and len(args) <= 2:
            out = _short(save(d, c, k, args[1] if len(args) == 2 else __version__))
        elif args[:1] == ["limits"] and len(args) <= 2:
            # (the helper of a version before GPT_SINCE names none)
            write_limits(d, limits_of(d, c, args[1] if len(args) == 2 else "0"))
            out = {}
        elif args[:1] == ["restore"] and len(args) <= 2:
            out = _short(restore(d, c, k, *args[1:]))
        else:
            print("usage: update_copy check | plan | save [VERSION] | limits [VERSION] | restore [VERSION]", file=sys.stderr)
            return 2
    except CopyError as e:
        print(json.dumps({"ok": False, "error": str(e), "code": e.code, **e.facts}))
        return 3 if e.code == "no_room" else 1
    except Exception as e:                                       # noqa: BLE001
        print(json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"[:600], "code": "failed"}))
        return 1
    print(json.dumps({"ok": True, **out}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
