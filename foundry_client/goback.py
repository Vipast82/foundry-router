"""Back to the release before the installed one (the Updates card's button, selfupdate.Updater.back).

The job itself is an update's: the same checks of the release, the same quiet moment, backup,
restarts, and the same way of undoing a half-made change. What is different stands here:

  find      which release that is. Only what this client's own notes say: the finished update
            that brought the commit the release checkout holds names the one that was there
            before it. Nobody can name another one.
  trial     before anything changes, the older release's own code, unpacked into a temporary
            folder, reads this machine's settings, the project profiles and the settings of the
            router's pages as the coordinator keeps them (copies), and says which versions of
            the database's tables it knows. What it cannot read, and the installed release can,
            stops the way back. It is asked again once the quiet moment is there.

Settings and databases stay as they are. The copy of the database from before the update is not
put back: everything done since would be lost.
"""
from __future__ import annotations
import foundry_platform as _plat

import glob
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile

from . import config, release_git as RG

# the first release whose client finishes such a job: before it the projects stayed paused
FIRST = "0.181.372"
KEEP = 5                                      # finished updates remembered apart from the history
RELEASE = re.compile(r"\d+(?:\.\d+){1,3}")
FIELDS = ("id", "tag", "release", "sha", "prior_sha", "prior_release", "ended_ts")
GUIDE = 'docs/CLIENT_MANAGER.md, "Rolling back an update", has the way by hand'


def version(v: str) -> tuple:
    return tuple(int(n) for n in re.findall(r"\d+", str(v or ""))[:4])


def remember(d: dict, job: dict) -> None:
    """A finished update, kept apart: ten failed tries push it out of the history."""
    if job.get("back"):
        return
    row = {k: job.get(k) for k in FIELDS}
    d["installs"] = ([row] + [r for r in d.get("installs") or [] if r.get("id") != row["id"]])[:KEEP]


def find(d: dict, head: str) -> dict:
    """{tag, release, sha, ended_ts} of the release before the one at `head`, or {why}."""
    rows = {}
    for r in [*(d.get("installs") or []), *(h for h in d.get("history") or []
                                            if h.get("status") == "done" and not h.get("back"))]:
        if isinstance(r, dict) and r.get("sha") and r.get("prior_sha"):
            rows.setdefault(r.get("id"), r)
    mine = [r for r in rows.values() if r["sha"] == head]
    if not mine:
        return {"why": "the installed release was not put here by an update of this client, so it does not "
                       "know which one was there before"}
    r = max(mine, key=lambda r: r.get("ended_ts") or 0)
    rel = str(r.get("prior_release") or "")
    if not RELEASE.fullmatch(rel) or version(rel) >= version(r.get("release")):
        return {"why": "what was installed before the last update is not an older release"}
    if version(rel) < version(FIRST):
        return {"why": f"v{rel} was installed before, and a client older than v{FIRST} cannot finish going back. {GUIDE}"}
    if not RG.key_pinned() or not RG._must_be_signed(rel):
        return {"why": f"v{rel} was installed before, and nothing says it is signed. {GUIDE}"}
    return {"tag": "v" + rel, "release": rel, "sha": r["prior_sha"], "ended_ts": r.get("ended_ts")}


def says(found: dict, installed: str) -> list:
    """What the page asks with, before it starts."""
    now = f"v{installed}" if installed else "the installed release"
    return [f"Go back from {now} to {found['tag']}, the release that was installed here before?",
            "What changes: the coordinator, the upgrade supervisor and this client run the older release. New sprint "
            "sessions wait while the running ones finish, as with an update.",
            "What stays: all settings, the projects and their queue, and the database with everything done since. The "
            "router, Kilo, OpenCode, Rojo and Blender are not touched.",
            "First it is checked that the older release is signed and can read these settings and this database. "
            "If not, nothing changes.",
            f"Afterwards automatic updates leave out {now}. Update now can install it again."]


# ------------------------------------------------------------------ can the older release read it?

DEFAULT = ("On the router's Automation page press the round arrow beside it, which takes it out of the store, and deploy. "
           "If there is no arrow: change the value, press the arrow that appears, and deploy. "
           "(Only switching it off is not enough: it is still stored then.) The coordinator takes that over within a "
           "few minutes, when no session works; then try again")
# a program of Foundry that an agent config starts
STARTS = re.compile(r'"-m"\s*,\s*"(foundry_\w+(?:\.\w+)*)"')

# argv: the unpacked release, the copy of client.toml ("" = none), the copy of the coordinator's
# state folder, then the project profiles as JSON: [[where it lies, the file to read], ...]
SCRIPT = r"""
import glob, importlib, json, os, re, sys, tomllib
tree, toml, state, profiles = os.path.realpath(sys.argv[1]), sys.argv[2], sys.argv[3], json.loads(sys.argv[4])
sys.path.insert(0, tree)
from foundry_client import config
assert os.path.realpath(config.__file__).startswith(tree + os.sep), "other code was loaded: " + config.__file__
out = {"settings": [], "unknown": [], "profiles": {}, "stored": {}, "tables": {}, "tried": [p[0] for p in profiles]}
out["modules"] = sorted(os.path.relpath(f, tree)[:-3].replace(os.sep, ".")
                        for f in glob.glob(os.path.join(tree, "foundry_*", "**", "*.py"), recursive=True))
if toml:
    from pathlib import Path
    with open(toml, "rb") as f:
        raw = tomllib.load(f)
    try:
        out["settings"] = [str(x) for x in config.validate(config.load(Path(toml)))]
    except Exception as e:
        out["settings"] = ["%s: %s" % (type(e).__name__, e)]
    def walk(have, known, at):
        for k, v in have.items():
            if k not in known:
                out["unknown"].append(at + k)
            elif isinstance(v, dict) and isinstance(known[k], dict) and known[k]:
                walk(v, known[k], at + k + ".")
    walk(raw, config.DEFAULTS, "")
def culprits(pid):
    # the stored settings without which the release would say something else
    from foundry_automation import document as D
    with open(os.path.join(state, "config", pid + ".json"), encoding="utf-8") as f:
        doc = json.load(f)["doc"]
    said = lambda d: sorted((e.get("path"), e.get("message")) for e in D.validate(d, pid)["errors"])
    all_, found = said(doc), []
    for path in D.flatten(doc.get("settings") or {}) if all_ else ():
        less = json.loads(json.dumps(doc))
        at = less["settings"]
        for k in path.split(".")[:-1]:
            at = at.get(k) if isinstance(at, dict) else None
        if isinstance(at, dict) and path.split(".")[-1] in at:
            at.pop(path.split(".")[-1])
            now = said(less)                    # one complaint less, or a shorter one
            if len(now) <= len(all_) and any(x not in now for x in all_):
                found.append(path)
    return found
if profiles:
    from foundry_coordinator.profile import from_raw
    from foundry_coordinator.config_pull import startup_overlay
    for shown, p in profiles:
        raw, kept = {}, True
        try:                                    # as the coordinator starts the project
            with open(p, "rb") as f:
                raw = tomllib.load(f)
            merged, kept = startup_overlay(state, raw)
            from_raw(merged, shown)
        except Exception as e:
            if not raw or kept is None:         # the project's own file
                out["profiles"][shown] = str(e)
                continue
            try:
                keys = culprits(str(raw.get("id") or ""))
            except Exception:
                keys = []
            out["stored"][shown] = {"project": str(raw.get("id") or ""), "why": str(e), "keys": keys}
from foundry_coordinator import store
out["tables"]["schema_version"] = int(store.SCHEMA_VERSION)
for f in sorted(glob.glob(os.path.join(tree, "foundry_coordinator", "*.py"))):
    with open(f, encoding="utf-8") as fh:
        text = fh.read()
    if re.search(r"^SCHEMA_NAME = ", text, re.M):
        m = importlib.import_module("foundry_coordinator." + os.path.basename(f)[:-3])
        out["tables"][m.SCHEMA_NAME] = max([1] + [int(s[0]) for s in m._STEPS])
    elif re.search(r"^STEPS\b.*= \[", text, re.M):
        m = importlib.import_module("foundry_coordinator." + os.path.basename(f)[:-3])
        out["tables"]["schema:" + os.path.basename(f)[:-3]] = len(m.STEPS)
print("FOUNDRY-TRIAL " + json.dumps(out))
"""


def unpack(git, deploy: str, sha: str, to: str) -> str:
    """The release's Python packages in `to`, without touching the checkout."""
    pack, tree = os.path.join(to, "release.tar"), os.path.join(to, "release")
    git(deploy, "archive", "--format=tar", "-o", pack, sha, timeout=300)
    with tarfile.open(pack) as t:
        want = [m for m in t.getmembers() if m.name.startswith("foundry_") and (m.isdir() or m.isfile())]
        t.extractall(tree, members=want, **({"filter": "data"} if hasattr(tarfile, "data_filter") else {}))
    return tree


def _profiles(profiles_dir: str) -> list:
    return sorted(glob.glob(os.path.join(glob.escape(profiles_dir), "*", "project.toml"))) if profiles_dir else []


def trial(git, python: str, deploy: str, sha: str, toml: str, profiles_dir: str, state_dir: str) -> dict:
    """What the release at `sha` makes of this machine: {settings, unknown, profiles, stored,
    tables, modules}, or {error}. The settings are copies, the profiles are only read; nothing
    is started."""
    tmp = tempfile.mkdtemp(prefix="foundry-back-")
    try:
        tree = unpack(git, deploy, sha, tmp)
        copy = ""
        if toml and os.path.isfile(toml):
            copy = os.path.join(tmp, "client.toml")
            shutil.copyfile(toml, copy)
        state = os.path.join(tmp, "state")            # the router's settings as the coordinator keeps them
        os.makedirs(os.path.join(state, "config"))
        for p in glob.glob(os.path.join(glob.escape(state_dir), "config", "*.json")):
            shutil.copyfile(p, os.path.join(state, "config", os.path.basename(p)))
        # a profile that is part of the release goes back with it; the others stay
        mine = []
        for p in _profiles(profiles_dir):
            try:
                rel = os.path.relpath(os.path.realpath(p), os.path.realpath(deploy))
            except ValueError:                        # another drive
                rel = ".."
            read = p if rel.startswith("..") else os.path.join(tree, rel)
            if not os.path.isfile(read):
                if not rel.startswith("..") and git(deploy, "ls-files", "--", rel).stdout.strip():
                    continue                          # the newer release's own: it goes with it
                read = p
            mine.append([p, read])
        env = {**os.environ, "FOUNDRY_CLIENT_CONFIG": copy or os.path.join(tmp, "none.toml"),
               "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8"}
        env.pop("PYTHONPATH", None)
        r = subprocess.run([python, "-c", SCRIPT, tree, copy, state, json.dumps(mine)], cwd=tree, env=env, capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=180, stdin=subprocess.DEVNULL,
                           creationflags=_plat.NO_WINDOW)
        for line in r.stdout.splitlines():
            if r.returncode == 0 and line.startswith("FOUNDRY-TRIAL "):
                return json.loads(line.split(" ", 1)[1])
        return {"error": (r.stderr or r.stdout).strip()[-400:] or f"exit code {r.returncode}"}
    except (OSError, ValueError, tarfile.TarError, subprocess.SubprocessError) as e:
        return {"error": f"{type(e).__name__}: {e}"[:400]}
    finally:
        RG.remove_tree(tmp)


def _set_here(path: str, raw: dict) -> bool:
    """Is this setting one the installed release knows, with another value than it is delivered with?"""
    have, known = raw, config.DEFAULTS
    for k in path.split("."):
        if not isinstance(known, dict) or k not in known or not isinstance(have, dict):
            return False
        have, known = have.get(k), known[k]
    return have != known


def _loaded(path: str, state_dir: str):
    """The project as the installed release starts it."""
    import tomllib
    from foundry_coordinator.config_pull import startup_overlay
    from foundry_coordinator.profile import from_raw
    with open(path, "rb") as f:
        merged, _ = startup_overlay(state_dir, tomllib.load(f))
    return from_raw(merged, path)


def _agent_configs(profiles: list, state_dir: str) -> list:
    """The projects' Kilo and OpenCode configs, those of the live tracks on this machine, and
    those the coordinator noted as holding the sessions' search."""
    from foundry_coordinator.kilo_config import agent_config_paths
    out = []
    for p in profiles:
        try:
            out += agent_config_paths(_loaded(p, state_dir))
        except Exception:                                         # noqa: BLE001
            continue                                  # a project that does not load now either
    db = os.path.join(state_dir, "coordinator.sqlite")
    for sql, take in (("SELECT data FROM tracks WHERE state IN ('planned','running','merging')",
                       lambda d: [] if d.get("host") else [d.get("kilo_config")]),
                      ("SELECT value FROM meta WHERE key LIKE 'session_search:%'", lambda d: d.get("files") or [])):
        try:
            c = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10) if os.path.isfile(db) else None
        except sqlite3.Error:
            continue
        try:
            for (row,) in c.execute(sql) if c else ():
                out += [x for x in take(json.loads(row or "{}")) if x]
        except (sqlite3.Error, ValueError, AttributeError, TypeError):
            pass                                      # no such table, or a row that says nothing
        finally:
            if c:
                c.close()
    return list(dict.fromkeys(out))


def left_behind(got: dict, profiles: list, state_dir: str) -> str:
    """An agent config that starts a program the older release does not have: that release would
    not take the entry out either. '' when there is none."""
    from foundry_coordinator.session_search import SERVER
    have = set(got.get("modules") or [])
    for path in _agent_configs(profiles, state_dir):
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError:
            continue
        gone = [m for m in STARTS.findall(text) if m not in have and m + ".__init__" not in have]
        if not gone and "foundry_coordinator.session_search" not in have and re.search(rf'"{SERVER}"\s*:\s*\{{', text):
            gone = ["foundry_coordinator.session_search"]
        if gone:
            return (f"{path} still starts {gone[0]}, which the older release does not have. The sessions' search "
                    f"(automation.session_search) writes that. {DEFAULT}")
    return ""


def cannot_run(got: dict, state_dir: str) -> str:
    """A project that runs here with a part of Foundry the older release does not have (one that is
    not a game, say): that release reads its settings, and then cannot start it. '' when there is none."""
    have = set(got.get("modules") or [])
    for path in got.get("tried") or []:
        try:
            p = _loaded(path, state_dir)
        except Exception:                                         # noqa: BLE001
            continue                                  # does not load now either
        mod = str(getattr(p, "adapter", "") or "").partition(":")[0].strip()      # module:Class
        if mod.startswith("foundry_") and mod not in have and mod + ".__init__" not in have:
            return (f"the older release cannot run project {p.id!r}: it has no {mod}. Finish or cancel its "
                    "sprints, merge or stop its tracks, and take the project out with `python -m foundry_coordinator "
                    f"remove-project {p.id}`; its settings file can be put back once the newer release is installed again")
    return ""


def look(got: dict, toml: str, tables: dict, profiles_dir: str = "", state_dir: str = "") -> tuple:
    """(what stops the way back, [settings that will do nothing meanwhile]) from a trial. What the
    installed release does not accept either is no reason."""
    if got.get("error"):
        return f"it could not be tried whether the older release can read this machine's settings: {got['error']}", []
    now, raw = [], {}
    if toml and os.path.isfile(toml):
        import tomllib
        with open(toml, "rb") as f:
            raw = tomllib.load(f)
        now = config.validate(config.peek(toml))
    bad = [x for x in got["settings"] if x not in now]
    if bad:
        return "the older release does not accept this machine's settings: " + "; ".join(bad)[:600], []
    for p, why in got["profiles"].items():
        try:
            _loaded(p, state_dir)
        except Exception:                                         # noqa: BLE001
            continue                                  # not readable now either
        return f"the older release cannot read a project's profile: {why}"[:600], []
    for p, s in got["stored"].items():
        try:
            _loaded(p, state_dir)
        except Exception:                                         # noqa: BLE001
            continue                                  # not in force now either
        keys = s.get("keys") or []
        return (f"the older release refuses the settings of project {s['project']!r} that come from the router, and would "
                "run it without any of them. " + (f"It does not take: {', '.join(keys[:12])}. " if keys else
                                                  f"It says: {s['why'][:300]}. ") + DEFAULT), []
    lacks = cannot_run(got, state_dir) if state_dir else ""
    if lacks:
        return lacks, []
    left = left_behind(got, _profiles(profiles_dir), state_dir) if state_dir else ""
    if left:
        return left, []
    ahead = [f"{k} is at version {v}, and the older release "
             + (f"knows it up to {got['tables'][k]}" if k in got["tables"] else "does not know it")
             for k, v in sorted(tables.items()) if v > got["tables"].get(k, 0)]
    if ahead:
        return ("the database was changed by a newer release in a way the older one cannot read (" + "; ".join(ahead)
                + "). The copy from before the update holds nothing done since, so it is not put back by itself. "
                + GUIDE), []
    return "", sorted(x for x in got["unknown"] if _set_here(x, raw))


def python_for(ops) -> str:
    """The Python the release checkout's code runs in, '' when there is none."""
    from .components import console_python
    return ops.venv_python() if ops.frozen() else console_python(sys.executable)
