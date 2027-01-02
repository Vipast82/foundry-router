"""`new-project --plan -`: a project from a plan that was agreed in the operator chat (v0.181.434).

The Foundry Client runs it. On standard input it gets {"plan", "place", "want", "order"}: the plan
(foundry_automation/talk_plan.py), what this machine is set to (foundry_client/talk_projects.py), and,
to make it, the hash the card showed and the order's number. It answers with one JSON object.

Without --live it says what would be made, and writes nothing at all. With --live it puts everything
together in memory again and goes on only when that gives the same hash: the folder, every file with its
content, the settings and the agent server's file.

What it has done stands in a journal in the state folder, and the lock beside it is held for as long as
it works. An order that stopped half way is not taken up again: the next run says what is there, and
takes away the files of its own journal, those only that are as it wrote them.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import sys
from pathlib import Path
from typing import Optional

import foundry_platform as PLAT
from foundry_automation import document as D
from foundry_automation import project_kind as PK
from foundry_automation import talk_plan as TP

from .newgame import PROFILES, ROUTER_ROOT, SeedError, _git, has_commits
from .newproject import TAKEN, _all_settings, kit_files, package_name, project_raw

PARTS = ("common", "python", "run")          # the starter files of a project made by talking
BRANCH = "main"
ORDER = re.compile(r"[A-Za-z0-9-]{4,64}\Z")
TRY = ("In a terminal, in the folder {folder}: python run.py (on Linux: python3 run.py). Packages it needs: "
       "python -m pip install -r requirements.txt")
HEAD = ("# written by Foundry from a plan agreed in the operator chat (projects/software/project.example.toml\n"
        "# holds the meaning of each line).\n")


def _same(p: str) -> str:
    return os.path.normcase(os.path.realpath(p))


def _inside(a: str, b: str) -> bool:
    """`a` is `b`, or lies in it."""
    a, b = _same(a), _same(b)
    return a == b or a.startswith(b.rstrip("\\/") + os.sep)


def _stands(folder: str, name: str) -> str:
    """What is called `name` in `folder` already, in any spelling of upper and lower case ("" = nothing)."""
    try:
        return next((x for x in os.listdir(folder) if x.casefold() == name.casefold()), "")
    except FileNotFoundError:
        return ""


def _recorded(state_dir: str, pid: str) -> bool:
    """The coordinator's records name this project (it was taken out once, say). Read only."""
    db = os.path.join(state_dir, "coordinator.sqlite")
    if not os.path.isfile(db):
        return False
    con = sqlite3.connect(Path(db).resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
    try:
        return any(con.execute(f"SELECT 1 FROM {t} WHERE project_id=? LIMIT 1", (pid,)).fetchone()
                   for t in ("projects", "tasks"))
    finally:
        con.close()


def _where(pid: str, place: dict, state_dir: str, paths: list, settings: list) -> tuple:
    """(the new project's folder, the folder of its settings). Raises SeedError when it cannot be there."""
    base = str(place.get("projects") or "")
    if not base:
        raise SeedError("this PC does not say where new projects go: set the folder for new projects on "
                        "the Foundry Client's page, Settings, Workspace")
    if not os.path.isabs(base):
        raise SeedError(f"the folder for new projects must be a whole path, not {base}")
    if os.path.lexists(base) and not os.path.isdir(base):
        raise SeedError(f"{base} is not a folder")
    homes = [p for p in paths if os.path.isdir(p)]
    if not homes:
        raise SeedError("the folder of the coordinator's project files is not there")
    base = os.path.realpath(base)
    folder = os.path.join(base, pid)
    there = _stands(base, pid)
    if there:
        raise SeedError(f"{os.path.join(base, there)} is there already; nothing is ever put into it from here")
    if not os.path.isdir(os.path.dirname(base)):
        raise SeedError(f"{os.path.dirname(base)} is not there")
    keep_out = [*(str(x) for x in place.get("keep_out") or [] if x), state_dir, str(PROFILES), str(ROUTER_ROOT),
                *homes, *(str((r.get("workspace") or {}).get("path") or "") for _, r in settings)]
    for k in filter(None, keep_out):
        if _inside(folder, k) or _inside(k, folder):
            raise SeedError(f"{folder} would lie in {k}, which has another use: choose another folder for "
                            "new projects on the Foundry Client's page")
    home = os.path.join(os.path.realpath(homes[0]), pid)
    for root in homes:
        there = _stands(root, pid)
        if there:
            raise SeedError(f"{os.path.join(root, there)} is there already, where the settings would go")
    return folder, home


def _free(pid: str, state_dir: str, settings: list) -> None:
    why = TP.id_problem(pid)
    if why or pid in TAKEN:
        raise SeedError(why or f"{pid} is a name Foundry uses itself")
    for f, raw in settings:
        if str(raw.get("id") or "").casefold() == pid:
            raise SeedError(f"a project called {pid} already exists: {f}")
    if os.path.exists(os.path.join(state_dir, "config", f"{pid}.json")) or _recorded(state_dir, pid):
        raise SeedError(f"the coordinator still has records of a project called {pid}: take another name")


def render(req: dict, state_dir: str, paths: list) -> dict:
    """Everything that would be made, in memory: {"parts", "made", "files", "settings", "agent", "card"}.
    Raises SeedError or PlanError with the reason when it cannot be made."""
    try:
        import tomli_w
    except ImportError:
        raise SeedError("this Python has no tomli_w: run the command with Foundry's own Python") from None
    import tomllib

    from . import agent_config as AC
    from .profile import from_raw
    from .projects.software import planned
    plan, place = TP.plan_of(req.get("plan")), dict(req.get("place") or {})
    if plan["kind"] != "project":
        raise SeedError("that is no plan for a new project")
    pid, name = plan["id"], plan["name"]
    settings = _all_settings([*paths, str(PROFILES)])
    _free(pid, state_dir, settings)
    folder, home = _where(pid, place, state_dir, paths, settings)
    who = _git(None, "var", "GIT_COMMITTER_IDENT", check=False)
    if who.returncode != 0:
        raise SeedError("git on this PC has no name to commit with: set user.name and user.email once "
                        "(git config --global)")
    if not place.get("opencode_url"):
        raise SeedError("a new project works with the OpenCode server of this PC, and that is switched off: "
                        "switch it on on the Foundry Client's page")
    try:
        with open(str(place.get("like") or ""), "rb") as f:
            router = dict(tomllib.load(f).get("foundry") or {})
    except (OSError, ValueError) as e:
        raise SeedError(f"the settings of this PC's own project cannot be read ({type(e).__name__}): the "
                        "router's address comes from there") from None
    if not router.get("url") or not router.get("key_env"):
        raise SeedError("this PC's own project names no router ([foundry] url and key_env)")

    package = package_name(pid)
    files = kit_files(PARTS, {"NAME": name, "ID": pid, "PACKAGE": package})
    sw = PK.DEFAULTS
    made = TP.made_sprints(plan["sprints"], 1, sw["acceptance_dir"] if sw["acceptance"] != "off" else "")
    files[TP.TASK_FILE] = TP.with_entries(files[TP.TASK_FILE].decode("utf-8"),
                                          [m["entry"] for m in made]).encode("utf-8") if made else files[TP.TASK_FILE]
    for m in made:
        files[m["spec"]] = m["text"].encode("utf-8")

    raw = project_raw(project_id=pid, name=name, workspace=folder, branch=BRANCH, url="", kit=PK.PYTHON,
                      checks=[], allow=[], client="opencode")
    raw["client"]["url"] = str(place["opencode_url"])
    raw["foundry"].update(url=str(router["url"]), key_env=str(router["key_env"]))
    raw["software"]["try_text"] = TRY.format(folder=folder.replace("\\", "/"))
    wrong = D.validate(D.import_profile(raw)[0], pid)["errors"]
    if wrong:
        raise SeedError("these settings are not valid: " + "; ".join(
            str(e.get("message") or e) if isinstance(e, dict) else str(e) for e in wrong[:4]))
    live = os.path.join(home, "project.toml")
    profile = from_raw(raw, live)
    text = (HEAD + tomli_w.dumps(raw)).encode("utf-8")
    source = str(place.get("provider_from") or "")
    try:
        agent = AC.write(profile, provider_from=source, apply=False)
    except (AC.AgentConfigError, OSError, ValueError) as e:
        raise SeedError(f"the agent server's file cannot be written from {source or 'nothing'}: {e}") from None
    personas = {r: str(raw["roles"].get(r) or "") for r in ("implementer", "reviewer")}
    lost = [p for p in personas.values() if agent["models"] and p not in agent["models"]]
    if lost:
        raise SeedError(f"{source} does not list the persona {', '.join(lost)}, so its agents could not work")

    tree = planned.PlannedTree({p: b.decode("utf-8", "replace") for p, b in files.items()})
    bad = planned.check(profile, state_dir, tree, made)
    if bad:
        raise SeedError("the sprints do not hold: " + "; ".join(bad))
    agent_text = agent["text"].encode("utf-8")
    parts = {"folder": folder, "branch": BRANCH, "files": {p: TP.sha(b) for p, b in files.items()},
             "settings": [live, TP.sha(text)], "agent": [agent["path"], TP.sha(agent_text)]}
    card = {"id": pid, "name": name, "kit": "Python", "folder": folder, "settings": live, "package": package,
            "agent_server": raw["client"]["url"], "agent_file": os.path.basename(agent["path"]),
            "left_out": list(agent["left_out"]),
            "router": raw["foundry"]["url"], "personas": personas,
            "checks": [{"name": c["name"], "command": list(c["command"])} for c in raw["verify"]["checks"]],
            "setup": list(raw["software"]["setup_command"]), "may_write": list(raw["workspace"]["allowed_dirs"]),
            "files": sorted(files), "try": raw["software"]["try_text"], "sprints": TP.lists_for_card(made)}
    return {"parts": parts, "made": TP.made_hash(parts), "files": files, "settings": (live, text),
            "agent": (agent["path"], agent_text), "card": card}


# ------------------------------------------------------------------ making it

class Journal:
    """What one order has made so far, written before each step."""

    def __init__(self, path: str):
        self.path, self.d = path, {}
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                self.d = json.load(f)

    def save(self, **more) -> None:
        self.d.update(more)
        with open(self.path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(self.d, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(self.path + ".tmp", self.path)

    def folder(self, path: str) -> None:
        self.save(dirs=[*self.d["dirs"], path])
        try:
            os.mkdir(path)
        except OSError:                      # one that is there is somebody else's: never ours to remove
            self.save(dirs=self.d["dirs"][:-1])
            raise

    def file(self, path: str, data: bytes) -> None:
        up, new = os.path.dirname(path), []
        while not os.path.isdir(up):
            new.append(up)
            up = os.path.dirname(up)
        for d in reversed(new):
            self.folder(d)
        self.d["files"].append([path, TP.sha(data)])
        self.save()
        try:
            f = open(path, "xb")
        except FileExistsError:
            self.d["files"].pop()
            self.save()
            raise
        with f:
            f.write(data)


def _plain(folder: str, *args) -> str:
    """git in the new folder, without the hooks that this PC may have set for every repository."""
    return _git(folder, "-c", "core.hooksPath=/dev/null", *args).stdout


def _odd(folder: str, files: dict) -> list:
    """Names in which the first commit differs from the planned files, content and all."""
    got = {}
    for row in _plain(folder, "ls-tree", "-r", "-z", "HEAD").split("\0"):
        if row:
            about, name = row.split("\t", 1)
            got[name] = about.split()[2]

    def blob(data: bytes, like: str) -> str:
        return hashlib.new("sha256" if len(like) == 64 else "sha1", b"blob %d\0" % len(data) + data).hexdigest()
    return sorted({*got, *files} - {p for p, b in files.items() if p in got and blob(b, got[p]) == got[p]})


def _commit_of(folder: str) -> str:
    """The project's first commit ("" = there is none). Never that of a repository around it."""
    if not os.path.isdir(os.path.join(folder, ".git")) or not has_commits(Path(folder)):
        return ""
    return _git(folder, "rev-parse", "HEAD").stdout.strip()


def _undo(j: Journal) -> list:
    """Take back what the journal names and nobody has touched. Returns what stays."""
    left = []
    for path, was in reversed(j.d.get("files") or []):
        if not os.path.lexists(path):
            continue
        try:
            with open(path, "rb") as f:
                same = not os.path.islink(path) and TP.sha(f.read()) == was
            if same:
                os.remove(path)
        except OSError:
            same = False
        if not same:
            left.append(path)
    git = str(j.d.get("git") or "")
    if git and os.path.isdir(git) and not os.path.islink(git) and \
            not _git(os.path.dirname(git), "rev-list", "--all", "-n", "1", check=False).stdout.strip():
        def writable(fn, p, _exc):           # git's own files are read-only on Windows
            with contextlib.suppress(OSError):
                os.chmod(p, stat.S_IWRITE)
                fn(p)
        shutil.rmtree(git, **({"onexc": writable} if sys.version_info >= (3, 12) else {"onerror": writable}))
        if os.path.exists(git):
            left.append(git)
    for path in reversed(j.d.get("dirs") or []):
        try:
            os.rmdir(path)
        except FileNotFoundError:
            pass
        except OSError:
            if not any(x.startswith(path + os.sep) for x in left):
                left.append(path)
    return left


def _end(j: Journal, why: str) -> dict:
    """The report of an order that did not get to its end, and what becomes of its files."""
    folder, live = str(j.d.get("folder") or ""), str(j.d.get("settings") or "")
    draft = live[:-len("project.toml")] + "project.draft.toml" if live else ""
    sha = _commit_of(folder) if folder else ""
    if sha:
        todo = ("" if os.path.isfile(live) else f" Its settings are not switched on: when the folder is as you "
                f"want it, rename {draft} to project.toml.") + " Then start the coordinator anew."
        out = {"ok": False, "stage": "part", "folder": folder, "sha": sha,
               "say": f"{why}. The project itself is made, in {folder}.{todo}"}
    else:
        left = _undo(j)
        out = {"ok": False, "stage": "nothing", "left": left,
               "say": f"{why}. Nothing was made" + (". These stay, because they are not as Foundry wrote them, "
                                                    f"or cannot be removed: {', '.join(left[:8])}" if left else "")}
    j.save(report=out)
    return out


def make(req: dict, state_dir: str, paths: list) -> dict:
    want, order = str(req.get("want") or ""), str(req.get("order") or "")
    if not re.fullmatch(r"[0-9a-f]{64}", want) or not ORDER.match(order):
        raise SeedError("an order needs the card's hash and a number")
    here = os.path.join(state_dir, "talk")
    os.makedirs(here, exist_ok=True)
    try:
        with PLAT.file_lock(os.path.join(here, "lock"), timeout=0):
            return _make(req, state_dir, paths, Journal(os.path.join(here, f"{order}.json")), want)
    except PLAT.LockTimeout:
        return {"ok": False, "busy": True, "say": "another process is making a project here"}


def _make(req: dict, state_dir: str, paths: list, j: Journal, want: str) -> dict:
    if j.d.get("report"):
        return j.d["report"]                 # the same order again: once is once
    if j.d:
        return _end(j, "It was stopped half way")
    got = render(req, state_dir, paths)
    if got["made"] != want:
        out = {"ok": False, "stage": "nothing",
               "say": "Nothing was made: something on this PC changed after the card was shown, so the result "
                      "would not be what the card says. Ask for a new check"}
        j.save(report=out)
        return out
    folder, (live, settings), (agent, agent_text) = got["parts"]["folder"], got["settings"], got["agent"]
    draft = os.path.join(os.path.dirname(live), "project.draft.toml")
    j.save(want=want, folder=folder, settings=live, files=[], dirs=[], git="")
    try:
        if not os.path.isdir(os.path.dirname(folder)):
            j.folder(os.path.dirname(folder))
        j.folder(folder)
        j.save(git=os.path.join(folder, ".git"))
        _plain(folder, "init", "-q")
        _plain(folder, "symbolic-ref", "HEAD", f"refs/heads/{BRANCH}")
        for rel, data in got["files"].items():
            j.file(os.path.join(folder, *rel.split("/")), data)
        _plain(folder, "add", "-A")
        staged = {x for x in _plain(folder, "ls-files", "-z").split("\0") if x}
        if staged != set(got["files"]):
            odd = sorted(staged ^ set(got["files"]))
            raise SeedError(f"git would not take exactly the planned files ({', '.join(odd[:5])})")
        j.file(agent, agent_text)
        j.file(draft, settings)
        _plain(folder, "commit", "-q", "-m", f"Start {got['card']['name']}",
               "-m", f"From a plan agreed in the operator chat. Plan: {want[:16]}")
        odd = _odd(folder, got["files"])
        if odd:
            raise SeedError("the first commit is not what the card showed, because git's own settings on this PC "
                            f"change files ({', '.join(odd[:8])})")
        if os.path.lexists(live):
            raise SeedError(f"{live} is there already")
        os.rename(draft, live)
    except BaseException as e:                                    # noqa: BLE001 (Ctrl-C too)
        out = _end(j, str(e) or type(e).__name__)
        if not isinstance(e, Exception):
            raise
        return out
    out = {"ok": True, "stage": "made", "folder": folder, "id": got["card"]["id"], "settings": live,
           "sha": _commit_of(folder), "made": want, "sprints": [s["id"] for s in got["card"]["sprints"]],
           "say": f"{got['card']['name']} is made, in {folder}" + (
               f". Not taken over into {got['card']['agent_file']}, because they can hold a key: "
               f"{', '.join(got['card']['left_out'][:8])}. If the router needs them, write them in yourself"
               if got["card"]["left_out"] else "")}
    j.save(report=out)
    return out


def answer(req: dict, state_dir: str, paths: list, live: bool) -> dict:
    """The command's answer. A reason not to make it is an answer too, never an error."""
    try:
        if live:
            return make(req, state_dir, paths)
        got = render(req, state_dir, paths)
    except (SeedError, TP.PlanError, OSError, ValueError, sqlite3.Error) as e:
        return {"ok": False, "stage": "nothing", "say": str(e) or type(e).__name__}
    return {"ok": True, "made": got["made"], "card": got["card"]}


def main(a, state_dir: str, paths: list, source: Optional[object] = None) -> int:
    try:
        req = json.loads((source or sys.stdin.buffer).read())
        if not isinstance(req, dict):
            raise ValueError("an object is needed")
    except ValueError as e:
        print(f"error: --plan: {e}", file=sys.stderr)
        return 2
    print(json.dumps(answer(req, state_dir, paths, bool(a.live))))
    return 0
