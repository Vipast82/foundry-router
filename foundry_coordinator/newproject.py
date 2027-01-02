"""`new-project` and `remove-project`: projects that are not games (v0.181.432).

  python -m foundry_coordinator new-project --id my-tool --name "My tool" \\
      --repo <empty repo url or folder> --kit python|blank [--check "lint=ruff check src"]
      [--client opencode|kilo] [--dest DIR] [--branch main] [--push [--yes]]
  python -m foundry_coordinator --state DIR --profiles DIR remove-project my-tool [--yes]

new-project works like new-game: it refuses a repository with commits or files, writes the starter
files of the kit and the first commit, pushes only with --push and an OK, and writes the first
settings as <profiles>/<id>/project.draft.toml, which the coordinator does not load.

remove-project takes a project out of Foundry and nothing else. Its settings file moves into the
coordinator's state folder, the Python environments made for its checks are deleted, and Foundry's
records of its sprints stay. The project's own folder and its history are never touched. A game is
refused.
"""

from __future__ import annotations

import contextlib
import json
import keyword
import os
import re
import shlex
import shutil
import sqlite3
import sys
import time
import tomllib
from pathlib import Path
from typing import Callable, Optional

from foundry_automation import document as D
from foundry_automation import project_kind as PK
from foundry_automation.talk_plan import no_name_here

from . import states as S
from .newgame import (ID_RE, PROFILES, RESERVED_IDS, ROUTER_ROOT, SeedError, _files, _git, _is_url,
                      _rel, _undo_render, has_commits, prepare_checkout, render_one)

KITS = ROUTER_ROOT / "kits" / "software"
EXAMPLE = PROFILES / "software" / "project.example.toml"
TAKEN = (*RESERVED_IDS, "software", "_template")
REMOVED = "removed"                           # under the state folder
CHECK_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,39}\Z")
TRACK_LIVE = ("planned", "running", "merging")
SETTINGS_FILES = ("project.toml", "project.draft.toml")


def add_parser(sub) -> None:
    x = sub.add_parser("new-project", help="start a project that is not a game: starter files, the first "
                                           "commit and a settings draft (refuses a repo with commits)")
    x.set_defaults(needs=x.error)
    x.add_argument("--id", default="", dest="project_id", help="needed (not with --plan)")
    x.add_argument("--name", default="")
    x.add_argument("--repo", default="", help="needed: the empty repo, a clone URL or a local folder")
    x.add_argument("--dest", default="", help="where to clone a URL (needed for a URL)")
    x.add_argument("--branch", default="main")
    x.add_argument("--kit", default="", choices=list(PK.KINDS),
                   help="needed. python: pytest in an environment Foundry keeps; blank: you name the commands")
    x.add_argument("--package", default="", help="python: the package's name (default: from --id)")
    x.add_argument("--check", action="append", default=[], metavar="NAME=COMMAND",
                   help="a command that has to succeed for a sprint to be done; repeat it for more. Split "
                        "like a shell would, or a JSON list of words. blank needs at least one")
    x.add_argument("--allow", action="append", default=[], metavar="PATH",
                   help="another file or folder sessions may change (repeat it for more)")
    x.add_argument("--client", default="opencode", choices=["opencode", "kilo"])
    x.add_argument("--push", action="store_true", help="push the first commit (asks for an OK)")
    x.add_argument("--yes", action="store_true", help="the OK for --push, given up front")
    x.add_argument("--draft-dir", default="", help="where <id>/project.draft.toml goes "
                                                   "(default: the first --profiles folder)")
    x.add_argument("--plan", default="", choices=["-"], help="for the Foundry Client: a plan agreed in the "
                   "operator chat, on standard input (talk_project.py). Says what would be made")
    x.add_argument("--live", action="store_true", help="with --plan: make it")
    x = sub.add_parser("remove-project", help="take a project that is not a game out of Foundry (its "
                                              "folder and its history stay as they are)")
    x.add_argument("project_id")
    x.add_argument("--yes", action="store_true", help="the OK, given up front")


def _ok(a, question: str, ask) -> bool:
    """--yes, or the person typed yes. Nobody there to ask = no."""
    try:
        return bool(a.yes) or (ask or input)(question).strip().lower() == "yes"
    except EOFError:
        return False


# ------------------------------------------------------------------ new-project

def package_name(project_id: str) -> str:
    p = re.sub(r"[^a-z0-9]+", "_", project_id.lower()).strip("_") or "app"
    if p[0].isdigit():
        p = "app_" + p
    if keyword.iskeyword(p) or p in sys.stdlib_module_names or p in ("tests", "src", "pytest"):
        p += "_app"
    return p


def read_check(text: str) -> dict:
    """{name, command} of one --check."""
    name, eq, line = str(text).partition("=")
    name, line = name.strip(), line.strip()
    if not eq or not line or not CHECK_NAME.match(name):
        raise SeedError(f'--check {text!r}: write it as name=command, for example "lint=ruff check src"')
    if line.startswith("["):
        try:
            words = json.loads(line)
        except ValueError as e:
            raise SeedError(f"--check {name}: not a JSON list ({e})") from None
        if not isinstance(words, list) or not words or not all(isinstance(w, str) and w for w in words):
            raise SeedError(f"--check {name}: a JSON list of words")
    else:
        if "\\" in line:
            raise SeedError(f"--check {name}: write / instead of \\, or give a JSON list of words")
        try:
            words = shlex.split(line)
        except ValueError as e:
            raise SeedError(f"--check {name}: {e}") from None
        odd = [w for w in words if w in ("&&", "||", ";", "|", ">", "<", "&")]
        if odd:
            raise SeedError(f"--check {name}: {odd[0]} belongs to a shell, and a check has none: give each "
                            "command a --check of its own, or put them in a script of the project")
    for w in words:
        why = PK.placeholder_problem(w)
        if why:
            raise SeedError(f"--check {name}: {w!r} {why}")
    return {"name": name, "command": words, "timeout_seconds": 900}


def project_raw(*, project_id: str, name: str, workspace: str, branch: str, url: str, kit: str,
                checks: list, allow: list, client: str, example: Path = EXAMPLE) -> dict:
    """The first settings, from the example."""
    with open(example, "rb") as f:
        raw = tomllib.load(f)
    raw["id"], raw["name"] = project_id, name
    raw["workspace"].update({"path": workspace.replace("\\", "/"), "branch": branch})
    if url:
        raw["workspace"]["clone_url"] = url
    sw = raw["software"]
    sw["kind"] = kit
    if kit == PK.BLANK:
        sw.update({"env": "none", "setup_command": [], "setup_files": []})
        raw["verify"]["checks"] = []
        raw["workspace"]["allowed_dirs"] = ["src", "tests", "docs", "README.md"]
    raw["workspace"]["allowed_dirs"] += [x for x in allow if x not in raw["workspace"]["allowed_dirs"]]
    raw["verify"]["checks"] += checks
    if client == "kilo":
        raw["client"].update({"kind": "kilo", "url": "http://127.0.0.1:4096",
                              "password_env": "KILO_SERVER_PASSWORD", "agent": "code"})
        raw["client"].pop("api", None)
    return raw


def kit_files(parts, values: dict) -> dict:
    """{path: bytes} of these folders of the starter files, filled in. Nothing is written."""
    out: dict = {}
    for part in parts:
        for src in _files(KITS / part):
            rel = _rel(src, KITS / part)
            to = rel.replace("_package_", values["PACKAGE"])
            if to in out:
                raise SeedError(f"{to} is in two parts of the starter files")
            out[to] = render_one(
                rel, src.read_bytes().replace(b"\r\n", b"\n"), values, {}, {})
    return out


def render(dst: Path, kit: str, values: dict) -> int:
    """Write common/ and the kit's own files into the empty checkout. Returns how many."""
    files = kit_files(("common", kit), values)
    for rel, data in files.items():
        target = dst / rel
        if target.exists():
            raise SeedError(f"{rel} already exists in {dst}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    return len(files)


def _all_settings(paths: list) -> list:
    """[(file, parsed)] of every project's live settings and draft that can be read."""
    files = []
    for p in paths:
        if os.path.isdir(p):
            files += [os.path.join(p, d, f) for d in sorted(os.listdir(p)) for f in SETTINGS_FILES]
        else:
            files.append(p)
    out = []
    for f in dict.fromkeys(os.path.abspath(x) for x in files):
        try:
            with open(f, "rb") as fh:
                out.append((f, tomllib.load(fh)))
        except (OSError, ValueError):
            continue
    return out


def seed(a, paths: list = (), *, say: Callable[[str], None] = print, ask: Optional[Callable[[str], str]] = None) -> dict:
    try:
        import tomli_w
    except ImportError:
        raise SeedError("this Python has no tomli_w: run the command with Foundry's own Python") from None
    pid = str(a.project_id).strip()
    if not ID_RE.match(pid):
        raise SeedError("--id: lower-case letters, digits, . _ - (start with a letter or digit)")
    if pid in TAKEN:
        raise SeedError(f"--id {pid} is a name Foundry uses itself")
    if no_name_here(pid):
        raise SeedError(f"--id: {no_name_here(pid)}")
    name = a.name.strip() or pid
    if re.search(r'["\\{}\x00-\x1f]', name) or len(name) > 200:
        raise SeedError("--name: no quotes, backslashes, braces or control characters, at most 200")
    package = (a.package or package_name(pid)).strip()
    if not package.isidentifier() or not package.isascii() or keyword.iskeyword(package):
        raise SeedError(f"--package {package}: letters, digits and _, not starting with a digit")
    if _is_url(a.repo) and not a.dest:
        raise SeedError("--dest: say into which folder the repository is cloned")
    checks = [read_check(c) for c in a.check]
    if a.kit == PK.BLANK and not checks:
        raise SeedError("--check: a blank project needs at least one, so that something says when a sprint "
                        'is done, for example --check "test=npm test"')
    for x in a.allow:
        if PK.path_problem(x):
            raise SeedError(f"--allow {x}: {PK.path_problem(x)}")
    folders = [p for p in paths if os.path.isdir(p)]
    root = Path(a.draft_dir or (folders[0] if folders else PROFILES))
    draft = root / pid / "project.draft.toml"
    for f, raw in _all_settings([*paths, str(root), str(PROFILES)]):
        if str(raw.get("id") or "") == pid:
            raise SeedError(f"a project called {pid} already exists: {f}")
    if any((root / pid / f).exists() for f in SETTINGS_FILES):
        raise SeedError(f"{root / pid} already holds a project's settings")
    url = a.repo if _is_url(a.repo) else ""

    def raw_for(path: Path, origin: str) -> dict:
        return project_raw(project_id=pid, name=name, workspace=str(path.resolve()), branch=a.branch,
                           url=origin, kit=a.kit, checks=checks, allow=a.allow, client=a.client)
    # before anything is made: settings that would be refused later are refused now
    doc, _, _ = D.import_profile(raw_for(Path(a.dest or a.repo), url))
    wrong = D.validate(doc, pid)["errors"]
    if wrong:
        raise SeedError("these settings are not valid: " + "; ".join(
            str(e.get("message") or e) if isinstance(e, dict) else str(e) for e in wrong[:4]))
    path, url = prepare_checkout(a.repo, a.dest or None, a.branch, why="new-project starts from an empty "
                                 "repository (docs/OTHER_PROJECTS.md says how to add one you have)")
    if a.push and not url:
        raise SeedError("--push needs a remote: --repo as a URL, or an origin")
    before = {p.name for p in path.iterdir()}
    with open(KITS / "kit.toml", "rb") as f:
        version = tomllib.load(f)["kit"]["version"]
    made = not draft.parent.exists()

    def undo() -> None:
        # a file stands where its folder should be: the draft was never written (NotADirectoryError
        # on Linux; Windows says "not found")
        with contextlib.suppress(FileNotFoundError, NotADirectoryError):
            draft.unlink()
        if made:
            with contextlib.suppress(FileNotFoundError, NotADirectoryError):
                draft.parent.rmdir()
        _undo_render(path, keep=before, drop_git=_is_url(a.repo))
    try:
        n = render(path, a.kit, {"NAME": name, "ID": pid, "PACKAGE": package})
        _git(path, "add", "-A")
        draft.parent.mkdir(parents=True, exist_ok=True)
        draft.write_text(
            "# written by `python -m foundry_coordinator new-project` from "
            "projects/software/project.example.toml.\n# A draft: the coordinator does not load it. "
            "Check the [client], [roles] and [foundry] lines,\n# then rename it project.toml.\n"
            + tomli_w.dumps(raw_for(path, url)), encoding="utf-8", newline="\n")
        # last: a repository with a commit is never taken back
        _git(path, "commit", "-q", "-m", f"Start {name}",
             "-m", f"Written by `python -m foundry_coordinator new-project` ({a.kit} kit {version}).")
    except BaseException as e:                                    # noqa: BLE001 (Ctrl-C too)
        if path.is_dir() and has_commits(path):
            raise
        try:
            undo()
        except Exception:                                         # noqa: BLE001
            raise SeedError(f"{e}; the files it wrote in {path} could not all be taken back: remove "
                            "them before running it again") from e
        if not isinstance(e, Exception):
            raise
        raise SeedError(f"{e}; nothing was kept in {path}, so the command can be run again") from e
    sha = _git(path, "rev-parse", "HEAD").stdout.strip()
    say(f"wrote {n} files into {path} and committed {sha[:12]} on {a.branch}")
    pushed = False
    if a.push:
        say(f"About to push {a.branch} ({sha[:12]}) to {url}.")
        if not _ok(a, "Type yes to push: ", ask):
            say(f"not pushed (no OK); push later with: git push -u origin {a.branch}")
        else:
            try:
                _git(path, "push", "-u", "origin", a.branch, timeout=900)
                pushed = True
                say(f"pushed {a.branch} to {url}")
            except SeedError as e:
                say(f"the push failed ({e}); the commit and the draft are kept")
    say(f"wrote the settings draft {draft}")
    say("The checks:")
    for c in raw_for(path, url)["verify"]["checks"]:
        say(f"  {c['name']}: {json.dumps(c['command'])}")
    say("They run code a model wrote, on this PC, as you: docs/OTHER_PROJECTS.md says what that means.")
    say("Next: check the [client], [roles] and [foundry] lines of the draft, rename it project.toml and "
        "restart the coordinator. A sprint is an entry in foundry/tasks.json (README.md shows one).")
    return {"path": str(path), "sha": sha, "pushed": pushed, "draft": str(draft), "files": n}


# ------------------------------------------------------------------ remove-project

def _find(pid: str, paths: list) -> list:
    """The settings files of the project `pid`, and of no other: [live file, draft beside it].
    Refuses a game, and an id that two live files have."""
    hits = [(f, raw) for f, raw in _all_settings(paths) if str(raw.get("id") or "") == pid]
    if not hits:
        raise SeedError(f"no project called {pid} in {', '.join(paths)}: say with --profiles where the "
                        "coordinator's project files are")
    if not all(PK.is_software(raw) for _, raw in hits):
        raise SeedError(f"{pid} is a game: remove-project only takes out a project made with new-project")
    live = [h for h in hits if not h[0].endswith(".draft.toml")]
    if len(live) > 1:
        raise SeedError(f"two files say they are {pid}: {', '.join(f for f, _ in live)}. Take the wrong "
                        "one away first")
    first = (live or hits)[0]
    return [first] + [h for h in hits if h is not first and os.path.dirname(h[0]) == os.path.dirname(first[0])]


def _running(state_dir: str, owner: str) -> str:
    """Why a coordinator may still be running on this state folder ("" = none is)."""
    from . import supervisor as SV
    from .store import _owner_dead
    if owner and not _owner_dead(owner):
        return f"process {owner} holds its records"
    rec = SV.read_pid_file(os.path.join(state_dir, SV.PID_FILE))
    if rec and SV.pid_matches(rec) is not False:
        return f"process {rec['pid']} of its process file is there"
    return ""


def _state_of(state_dir: str, pid: str, workspace: str, live: bool) -> list:
    """What is not finished of this project, from the coordinator's own records: sprints with a state
    that is not an end, approved ones that wait, tracks. Read only. Refuses whenever these records
    cannot answer: a folder no coordinator used, or one whose coordinator never had this project."""
    db = os.path.join(state_dir, "coordinator.sqlite")
    if not os.path.isfile(db):
        raise SeedError(f"no coordinator has used {state_dir}: give the running one's folder with --state. "
                        "Nothing was changed")
    try:
        con = sqlite3.connect(Path(db).resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
        try:
            row = con.execute("SELECT value FROM meta WHERE key='owner'").fetchone()
            owner = str((json.loads(row[0]) or {}).get("id") or "") if row and row[0] else ""
            known = con.execute("SELECT workspace FROM projects WHERE project_id=?", (pid,)).fetchone()
            states = dict(con.execute("SELECT task_id, state FROM tasks WHERE project_id=?", (pid,)))
            queue = [r[0] for r in con.execute("SELECT task_id FROM queue WHERE project_id=?", (pid,))]
            tracks = [r[0] for r in con.execute(
                "SELECT name FROM tracks WHERE project_id=? AND state IN (%s)"
                % ",".join("?" * len(TRACK_LIVE)), (pid, *TRACK_LIVE))]
        finally:
            con.close()
    except (sqlite3.Error, ValueError, AttributeError) as e:
        raise SeedError(f"the coordinator's records cannot be read ({e}): nothing was changed") from None
    why = _running(state_dir, owner)
    if why:
        raise SeedError(f"the coordinator is running ({why}): stop it, run this again, and start it")

    def same(x: str) -> str:
        return os.path.normcase(os.path.realpath(x))
    if live and (not known or same(str(known[0] or "")) != same(workspace)):
        raise SeedError(f"the coordinator of {state_dir} never had {pid} with the folder {workspace}: give the "
                        "right folder with --state. (If none was ever started with it, rename project.toml back "
                        "to project.draft.toml)")
    return ([f"{t} ({s})" for t, s in sorted(states.items()) if s not in S.TERMINAL]
            + [f"{t} (approved)" for t in queue if t not in states] + [f"track {t}" for t in tracks])


def remove(a, state_dir: str, paths: list, *, say: Callable[[str], None] = print,
           ask: Optional[Callable[[str], str]] = None) -> dict:
    from .projects.software import place as PL
    pid = str(a.project_id).strip()
    if not ID_RE.match(pid):
        raise SeedError("that is not the id of a project")
    if not (a.state or os.environ.get("FOUNDRY_COORD_STATE")):
        raise SeedError("say with --state which folder the coordinator keeps its records in: whether it "
                        "runs, and whether a sprint is open, is read there")
    hits = _find(pid, paths or [str(PROFILES)])
    file, raw = hits[0]
    folder = str((raw.get("workspace") or {}).get("path") or "")
    left = _state_of(state_dir, pid, folder, live=not file.endswith(".draft.toml"))
    if left:
        raise SeedError(f"{pid} has work that is not finished: {', '.join(left[:8])}"
                        + (f" and {len(left) - 8} more" if len(left) > 8 else "")
                        + ". Finish or cancel it first")
    say(f"{pid} is taken out of Foundry. Its folder {folder} and its history stay as they are.")
    if not _ok(a, "Type yes to go on: ", ask):
        raise SeedError("nothing was changed (no OK)")
    home = os.path.dirname(file)
    dest = os.path.join(state_dir, REMOVED, f"{pid}-{time.strftime('%Y%m%d-%H%M%S')}")
    os.makedirs(dest)
    # the router's settings as this coordinator last stored them go along: a new project with the same
    # id must not start with them
    stored = os.path.join(state_dir, "config", f"{pid}.json")
    moves = [f for f, _ in hits] + ([stored] if os.path.isfile(stored) else [])
    for m in moves:
        shutil.move(m, os.path.join(dest, os.path.basename(m)))
    try:
        os.rmdir(home)                                # only when nothing else is in it
    except OSError:
        pass
    PL.remove(os.path.join(state_dir, PL.ENVS, pid))
    say(f"Its settings are in {dest}. To take it back, move {os.path.basename(file)} to {home} and restart "
        "the coordinator.")
    say("The records of its sprints stay, and the router still lists it with its settings there. "
        "Keys made only for this project can be removed on the router's Access page.")
    return {"kept": dest, "moved": [os.path.basename(m) for m in moves], "folder": folder}


def main(a, state_dir: str, paths: list) -> int:
    if a.cmd == "new-project" and a.plan:
        from . import talk_project
        return talk_project.main(a, state_dir, paths)
    if a.cmd == "new-project":
        lost = [f for f, v in (("--id", a.project_id), ("--repo", a.repo), ("--kit", a.kit)) if not v]
        if lost or a.live:
            a.needs("the following arguments are required: " + ", ".join(lost or ["--plan"]))
    try:
        if a.cmd == "new-project":
            seed(a, paths)
        else:
            remove(a, state_dir, paths)
    except (SeedError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    return 0
