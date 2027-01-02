"""New Roblox game (v0.181.321, Roblox game factory plan phase 4, item 4.7, plan 7.2, D18).

The page /ui/newgame and its routes under /control/api/newgame, for anyone signed in to the
control center who may change things: an admin (who may make the game for any user) or a
user who is not an admin (and the keys of such a user). An operator key that belongs to no
user only reads.

- GET /control/api/newgame: the choices, what the creator's user was given (agents, slots)
  and the games made here that the session may see.
- POST /control/api/newgame {id, name, repo, studio_sync, studio_only, client, assets,
  test_place_id, test_universe_id, live_universe_id, live_place_id, owner?}:
  1. The id must be new across every user: never a deployed or drafted project, an owned
     one, a machine's project, a reserved id or the router's own document (a plain refusal).
  2. The project's first settings draft is built from the kit's project.example.toml, the
     same draft `python -m foundry_coordinator new-game` writes (7.1 step 4); local keys are
     left out. An admin deploys a project's first version (v0.181.318).
  3. The project belongs to whoever made it (D18); an admin may name any user, or nobody
     (the first admin's).
  4. Nothing is given to it (no self-granted resources): it draws from the slots and agents
     the admin gave its owner; the answer says when there are none yet.
  5. The repo is seeded on the owner's workstation, where git has the owner's own access:
     the answer carries the `new-game` command (7.1 step 3; it never writes into a repo that
     has commits). A game that lives only in Studio is recorded as such: its Studio import
     (phase 5) comes before its first sprint.
  The checks, the draft and the owner are written under the users' write lock, so two
  people can never take one id.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import re
import threading
import time
from typing import Optional

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

from .control_api import ControlError, _err as _cerr, _op

router = APIRouter()
P = "/control/api/newgame"
ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,40}\Z")
# no quotes, $, %, ;, `, backslashes, < > or control characters: the name goes into a command
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._,:+?#/-]{0,79}\Z")   # bash, PowerShell and cmd
# a clone URL with no shell characters and no user:password part
REPO_RE = re.compile(r"^(?:https://[A-Za-z0-9._~:/%+=-]{3,300}|ssh://[A-Za-z0-9._~:/%+=@-]{3,300}"
                     r"|git@[A-Za-z0-9._-]{1,200}:[A-Za-z0-9._~/%+=-]{1,200})$")
RESERVED = ("shared", "lane", "router", "foundry", "admin")
MAX_OPEN = 10                            # never-deployed games per owner
MAX_BODY = 64_000
MAX_ID = 2_147_483_647 * 1000            # Roblox ids are positive integers
TABLE = """CREATE TABLE IF NOT EXISTS new_games (
  project TEXT PRIMARY KEY, owner TEXT, created_ts REAL, created_by TEXT, repo TEXT,
  studio_sync TEXT, studio_only INTEGER, client TEXT, assets INTEGER)"""


class GameError(ControlError):
    pass


def _guard(fn):
    @functools.wraps(fn)
    async def wrap(*a, **k):
        from .automation_store import StoreError
        try:
            return await fn(*a, **k)
        except ControlError as e:
            return _cerr(e)
        except StoreError as e:
            return _cerr(GameError(str(e), e.code, e.status))
        except Exception as e:                                   # noqa: BLE001
            from .git_servers import GitServerError
            if isinstance(e, GitServerError):                    # v0.181.333
                return _cerr(GameError(str(e), e.code, e.status))
            raise
    return wrap


def _svc(request: Request):
    return request.app.state.services


def _ensure(db) -> None:
    db.execute(TABLE)


def _full(s: dict) -> bool:
    from .owner_settings import _full as full
    return full(s)


def creator(request: Request, s: dict) -> str:
    """The user who makes the game: an admin's own name ("" for an admin key nobody was
    given: the first admin's), a user's session, or the owner of a user's key."""
    if s.get("user_session"):
        if s.get("user"):
            return str(s["user"])
        actor = str(s.get("actor") or "")    # an admin user's session: "user:<name>"
        return actor[5:] if actor.startswith("user:") else ""
    from .owners import key_owner_user, live_owner
    svc = _svc(request)
    u = key_owner_user(svc, str(s.get("client_id") or ""))
    if u is not None:
        return str(u["name"]) if u.get("enabled") else ""
    c = next((c for c in svc.config_store.config.clients or []
              if c.name == str(s.get("client_id") or "")), None)
    return live_owner(svc, str(getattr(c, "owner", "") or "")) if c is not None else ""


def _may_make(request: Request, s: dict) -> str:
    """'admin' or 'user'; an operator key that belongs to no user only reads."""
    if _full(s):
        return "admin"
    if s.get("role") == "user" and creator(request, s):
        return "user"
    raise GameError("a new game is made by an admin or a signed-in user", "admin_only", 403)


# every router table that keeps rows by project (data of a project nobody stores any more
# still names it: alerts, questions, pause status, lane state, chats, leases, training)
DATA_TABLES = ("cc_actions", "cc_alerts", "cc_artifacts", "cc_build_runs", "cc_coord_events",
               "cc_feed", "cc_lane_state", "cc_lane_units", "cc_messages", "cc_parts",
               "cc_pending", "cc_project_status", "cc_sessions", "cc_snapshots", "cc_tasks",
               "cc_transitions", "helper_admissions", "work_sessions", "work_tasks",
               "work_events", "chat_threads", "agent_leases", "training_outcomes",
               "session_grades", "sprint_files", "owner_compare_state", "owner_compare_cases",
               "owner_compare_acts",
               "training_episodes", "automation_audit", "automation_applied",
               "automation_revisions", "walk_rows", "walk_log", "picture_asks",
               "picture_labels", "owner_watch_log", "owner_watch_state", "owner_chat_msgs",
               "owner_chat_memory", "owner_chat_pics", "owner_chat_turns",
               "owner_acts", "owner_acts_stop",
               "owner_acts_modes", "owner_orders",
               "owner_jobs", "owner_job_sprints", "owner_job_asks")


def _heartbeat_projects(svc) -> set:
    """Projects a coordinator reports (also one run from its own files only)."""
    import json as _json
    out = set()
    for r in svc.db.query("SELECT detail FROM cc_sources"):
        try:
            d = _json.loads(r.get("detail") or "{}") or {}
        except ValueError:
            continue
        p = d.get("projects")
        out |= {str(x) for x in (p if isinstance(p, (list, dict)) else []) if x}
    return out


def _data_names(svc, pid: str) -> str:
    """The first router table that already has rows for this project id ("" = none).
    Raises when a table that exists cannot be read (the caller refuses)."""
    have = {str(r["name"]) for r in
            svc.db.query("SELECT name FROM sqlite_master WHERE type='table'")}
    for t in DATA_TABLES:
        if t not in have:
            continue                       # not made yet on this router
        cols = {str(r["name"]) for r in svc.db.query(f"PRAGMA table_info({t})")}
        col = "project_id" if "project_id" in cols else ("project" if "project" in cols else "")
        if not col:
            continue
        if svc.db.query_one(f"SELECT 1 AS x FROM {t} WHERE {col}=? LIMIT 1", (pid,)):
            return t
    return ""


def taken(svc, pid: str, ours: Optional[dict] = None) -> str:
    """Why an id cannot be used ("" = free). Anything that names a project already (data,
    keys, secrets, machines, a coordinator's report) counts; a source that cannot be read
    refuses (fail closed). `ours`: the LAN repo this request made (v0.181.333), whose secret
    group holds only its deploy key; that group does not count."""
    from foundry_automation import ROUTER_DOC
    from foundry_coordinator.newgame import RESERVED_IDS
    if pid in RESERVED_IDS or pid == ROUTER_DOC or pid in RESERVED or \
            any(pid.startswith(r + "-") or pid.startswith(r + "_") for r in RESERVED):
        return f"{pid} is reserved"
    if pid in {str(r.get("project") or "") for r in svc.automation.projects()}:
        return f"a project named {pid} already exists"
    try:
        groups = set(svc.secret_store.groups()) if getattr(svc, "secret_store", None) else set()
    except Exception:                                            # noqa: BLE001
        return "the secret groups could not be read: try again"
    if pid in groups and not _only_ours(svc, pid, ours):
        return f"a secret group named {pid} already exists"
    cfg = svc.config_store.config
    if any(pid in (getattr(c, "projects", None) or []) for c in cfg.clients or []):
        return f"a key is already limited to a project named {pid}"
    from . import owner_keys
    if owner_keys.names_project(svc.db, pid):
        return f"a key is already limited to a project named {pid}"
    try:
        if any(a.project == pid for a in cfg.agent_leases.assignments):
            return f"an agent assignment already names a project {pid}"
        if pid in _heartbeat_projects(svc):
            return f"a coordinator already reports a project named {pid}"
        t = _data_names(svc, pid)
    except Exception:                                            # noqa: BLE001
        return "the router's records could not be read: try again"
    if t:
        return f"the router already keeps data for a project named {pid} ({t})"
    from .owners import _ensure as _owners_table
    _owners_table(svc.db)                  # any owner row, also one naming a deleted user
    if svc.db.query_one("SELECT 1 FROM project_owners WHERE project=?", (pid,)):
        return f"a project named {pid} already exists"
    try:
        from .machines import Machines
        if any(pid in Machines.projects_of(m) for m in svc.machines.list()):
            return f"a machine already works on a project named {pid}"
    except Exception:                                            # noqa: BLE001
        return "the machines could not be read: try again"
    _ensure(svc.db)
    if svc.db.query_one("SELECT 1 FROM new_games WHERE project=?", (pid,)):
        return f"a project named {pid} already exists"
    try:                                   # v0.181.333: a repo or mirror an old game left
        from . import git_repos as GR
        row = GR.repo_of(svc, pid)
        if row and not (ours and (row["server"], row["owner"], row["repo"]) ==
                        (ours["server"], ours["owner"], ours["repo"])):
            return (f"a repo was made for a game named {pid} before ({row['owner']}/"
                    f"{row['repo']}); an admin can forget it on Access -> Git servers")
        if svc.db.query_one("SELECT 1 FROM git_mirrors WHERE project=?", (pid,)):
            return f"a git mirror still names a project {pid}"
    except Exception:                                            # noqa: BLE001
        return "the git repo records could not be read: try again"
    return ""


def _int_id(b: dict, k: str) -> int:
    v = b.get(k)
    if v in (None, ""):
        return 0
    if isinstance(v, bool):
        raise GameError(f"{k} is a number (the Roblox id)")
    try:
        n = int(str(v).strip())
    except (TypeError, ValueError):
        raise GameError(f"{k} is a number (the Roblox id)") from None
    if n < 0 or n > MAX_ID:
        raise GameError(f"{k} is a positive number")
    return n


def _only_ours(svc, pid: str, ours: Optional[dict]) -> bool:
    """The group holds only the deploy key of the repo this request made (its row matches)."""
    if not ours:
        return False
    try:
        from . import git_repos as GR
        names = {x["name"] for x in svc.secret_store.list() if x["group"] == pid}
        row = GR.repo_of(svc, pid)
    except Exception:                                            # noqa: BLE001
        return False
    return names == {GR.DEPLOY_KEY_SECRET} and bool(row) and \
        (row["server"], row["owner"], row["repo"]) == (ours["server"], ours["owner"],
                                                       ours["repo"])


def _repo_host_ok(repo: str) -> bool:
    """The host starts with a letter or digit (never an option for git or ssh), and an
    ssh:// URL names at most a user, never a password."""
    if repo.startswith("git@"):
        host = repo[4:].split(":", 1)[0]
    else:
        rest = repo.split("://", 1)[1]
        netloc = rest.split("/", 1)[0]
        if "@" in netloc:
            user, netloc = netloc.rsplit("@", 1)
            if ":" in user or not user:
                return False
        host = netloc.split(":", 1)[0]
    return bool(host) and host[0].isalnum()


def clean(b: dict) -> dict:
    from foundry_coordinator.newgame import CLIENTS, SYNC_MODES
    pid = str(b.get("id") or "").strip()
    if not ID_RE.match(pid):
        raise GameError("id: 2-41 lower-case letters, digits, _ or -, starting with a letter",
                        "bad_id")
    name = str(b.get("name") or "").strip() or pid
    if not NAME_RE.match(name):
        raise GameError("name: up to 80 letters, digits, spaces and . _ , : + ? # / -, "
                        "starting with a letter or digit", "bad_name")
    repo = str(b.get("repo") or "").strip()
    if repo and not (REPO_RE.match(repo) and _repo_host_ok(repo)):
        raise GameError("repo: an https://, ssh:// or git@ clone URL with no password in it "
                        "(or empty for now)", "bad_repo")
    sync = str(b.get("studio_sync") or "mcp_push")
    if sync not in SYNC_MODES:
        raise GameError(f"studio_sync is one of {', '.join(SYNC_MODES)}")
    client = str(b.get("client") or "opencode")
    if client not in CLIENTS:
        raise GameError(f"client is one of {', '.join(CLIENTS)}")
    studio_only = b.get("studio_only") is True
    if studio_only and sync == "rojo":
        raise GameError("a game that lives only in Studio uses mcp_push or manual, not rojo")
    ids = {k: _int_id(b, k) for k in ("test_place_id", "test_universe_id", "live_universe_id",
                                      "live_place_id")}
    if ids["live_place_id"] and ids["live_place_id"] == ids["test_place_id"]:
        raise GameError("the TEST place and the LIVE place must differ")
    if ids["test_universe_id"] and ids["test_universe_id"] == ids["live_universe_id"]:
        raise GameError("the TEST universe and the LIVE universe must differ")
    git_server = str(b.get("git_server") or "").strip()
    git_repo = str(b.get("git_repo") or "").strip() or pid
    if git_server:                         # v0.181.333 (D36): the repo is made on a LAN server
        from .git_servers import NAME_RE as SERVER_RE
        from .git_repos import REPO_RE as GIT_REPO_RE
        if not SERVER_RE.match(git_server):
            raise GameError("git_server: a git server's name from Access -> Git servers")
        if repo:
            raise GameError("a repo made on the LAN git server has its URL made for it: leave "
                            "the clone URL empty", "bad_repo")
        if not GIT_REPO_RE.match(git_repo) or git_repo.lower().endswith(".git"):
            raise GameError("git_repo: letters, digits, _ . - (up to 100)", "bad_repo")
    # v0.181.371 (plan 12.2): "both": the primary above, and a mirror on the other side. It is
    # set up once the game exists (its token lives in the game's own secret group)
    mirror = b.get("mirror") or None
    if mirror is not None:
        mirror = _clean_mirror(mirror, git_server, repo)
    roles = b.get("roles") or {}
    if not isinstance(roles, dict) or any(
            k not in ROLES or not isinstance(v, str) or (v.strip() and not PERSONA_RE.match(
                v.strip()))
            for k, v in roles.items()):
        raise GameError(f"roles: {{role: persona}} for the roles {', '.join(ROLES)}",
                        "bad_roles")
    roles = {k: v.strip() for k, v in roles.items() if v.strip()}
    return {"id": pid, "name": name, "repo": repo, "studio_sync": sync, "client": client,
            "assets": b.get("assets") is not False, "studio_only": studio_only,
            "git_server": git_server, "git_repo": git_repo if git_server else "", **ids,
            "roles": roles, "mirror": mirror}


MIRROR_TOKEN = "GITHUB_MIRROR_TOKEN"


def _clean_mirror(m, git_server: str, repo: str) -> dict:
    """{kind: "push", remote_url} beside a repo made on the LAN server, or {kind: "pull",
    server} beside a GitHub repo -> what the page finishes once the game is made."""
    from .git_servers import NAME_RE as SERVER_RE
    if not isinstance(m, dict) or m.get("kind") not in ("push", "pull"):
        raise GameError('mirror: {"kind": "push", "remote_url"} or {"kind": "pull", "server"}',
                        "bad_mirror")
    if m["kind"] == "push":
        url = str(m.get("remote_url") or "").strip()
        if not git_server:
            raise GameError("a GitHub mirror goes with a repo made on the LAN git server",
                            "bad_mirror")
        if url and not (REPO_RE.match(url) and url.startswith("https://") and
                        _repo_host_ok(url)):
            raise GameError("mirror: the GitHub repo's https clone URL, with no password in it "
                            "(or empty for now)", "bad_mirror")
        return {"kind": "push", "server": git_server, "remote_url": url,
                "token_secret": MIRROR_TOKEN}
    server = str(m.get("server") or "").strip()
    if git_server or not repo.startswith("https://"):
        raise GameError("a LAN copy goes with a GitHub repo given by its https clone URL",
                        "bad_mirror")
    if not SERVER_RE.match(server):
        raise GameError("mirror server: a git server's name from Access -> Git servers",
                        "bad_mirror")
    return {"kind": "pull", "server": server, "remote_url": repo, "token_secret": MIRROR_TOKEN}


# v0.181.341 (gap audit item 32, plan 7.2): the personas a new game's roles use, picked on
# the page from those the creator may use (an admin: every enabled persona; a user: their
# allowed list, D45); a role left out keeps the kit's default
ROLES = ("implementer", "planner", "reviewer", "deep_reviewer", "visual_reviewer")
PERSONA_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:+-]{0,99}\Z")


def allowed_personas(svc, kind: str, me: str) -> list:
    names = [str(p["virtual_name"]) for p in svc.personas.list(enabled_only=True)
             if PERSONA_RE.match(str(p["virtual_name"]))]        # names a role can hold
    if kind == "admin":
        return names
    from . import users as U
    lim = U.user_personas(svc, me)
    if not lim:
        return names
    return [n for n in names if n in lim or n.split(":")[0] in lim]


def _limited_users(svc, names: list) -> dict:
    """{user: the personas a game made for them may use}, only for users that limit (D45)."""
    out = {}
    for n in names:
        if _is_user(svc, n):
            from . import users as U
            if U.user_personas(svc, n):
                out[n] = allowed_personas(svc, "user", n)
    return out


def _is_user(svc, name: str) -> bool:
    """True for a non-admin user while users are on (an admin's personas are never limited,
    and D45 limits only while users are on)."""
    from . import users as U
    from .owners import users_on
    if not users_on(svc):
        return False
    U.store_svc(svc)
    r = svc.db.query_one("SELECT role FROM users WHERE name=?", (str(name or ""),))
    return bool(r) and r["role"] != "admin"


@functools.lru_cache(maxsize=1)
def _role_defaults() -> tuple:
    import tomllib
    from foundry_coordinator import newgame as NG
    with open(NG.EXAMPLE, "rb") as f:
        r = tomllib.load(f).get("roles") or {}
    return tuple((k, str(r.get(k) or "")) for k in ROLES)


def role_defaults() -> dict:
    """The kit's [roles] personas (project.example.toml), shown as each role's default."""
    return dict(_role_defaults())


def draft_doc(g: dict) -> dict:
    """The first settings draft, as the kit's new-game command writes it (local keys out)."""
    from foundry_automation.document import import_profile
    from foundry_coordinator import newgame as NG
    raw = NG.project_raw(
        project_id=g["id"], name=g["name"], workspace="", branch="main", url=g["repo"],
        push_url="", studio_sync=g["studio_sync"], client=g["client"], assets=g["assets"],
        env_prefix=NG.default_env_prefix(g["id"]),
        ids={"test_universe": g["test_universe_id"], "test_place": g["test_place_id"],
             "live_universe": g["live_universe_id"], "live_place": g["live_place_id"]},
        rojo_port=int(g.get("rojo_port") or NG.DEFAULT_ROJO_PORT),
        push_bridge_port=int(g.get("push_bridge_port") or NG.DEFAULT_PUSH_BRIDGE_PORT),
        studio_only=bool(g.get("studio_only")))
    for k, v in (g.get("roles") or {}).items():
        raw.setdefault("roles", {})[k] = v
    doc, _dropped, _notes = import_profile(raw, g["id"])
    return doc


def _q(v) -> str:
    """One argument in single quotes (bash and PowerShell both take it literally); the
    fields are checked to hold no quote, but one would be doubled for PowerShell."""
    return "'" + str(v).replace("'", "''") + "'"


def _flat_settings(svc):
    """(project, flattened settings) of every project's draft AND latest revision (an
    undeployed draft may have changed an id the deployed revision still uses). A row that
    cannot be read raises (the caller refuses)."""
    from foundry_automation.document import flatten
    st = svc.automation
    for r in st.projects():
        p = str(r.get("project") or "")
        if not p:
            continue
        for row in (st._draft_row(p), st._latest(p)):
            if row:
                yield p, flatten((row.get("doc") or {}).get("settings") or {})


def ids_in_use(svc) -> dict:
    """{Roblox id: project} of every place and universe id any project's settings hold
    (TEST, LIVE, never-publish, slots)."""
    out = {}
    for p, flat in _flat_settings(svc):
        for k, v in flat.items():
            leaf = k.rsplit(".", 1)[-1]
            if not (leaf.endswith("place_id") or leaf.endswith("universe_id")
                    or leaf.endswith("place_ids") or leaf == "never_publish_place_ids"):
                continue
            for x in (v if isinstance(v, list) else [v]):
                if isinstance(x, int) and not isinstance(x, bool) and x > 0:
                    out.setdefault(x, p)
    return out


def ports_in_use(svc, skip: str = "") -> dict:
    """v0.181.340 (gap audit): {port: project} of every project's Rojo and push bridge ports.
    A project whose settings name none uses the defaults (34872, 34873), so those count."""
    from foundry_coordinator import newgame as NG
    out = {}
    for p, flat in _flat_settings(svc):          # each draft and revision on its own
        if p == skip:
            continue
        got = set()
        for k, v in flat.items():
            leaf = k.rsplit(".", 1)[-1]
            if leaf in ("rojo_port", "push_bridge_port") and isinstance(v, int) \
                    and not isinstance(v, bool):
                out.setdefault(v, p)
                got.add(leaf)
        for leaf, port in (("rojo_port", NG.DEFAULT_ROJO_PORT),
                           ("push_bridge_port", NG.DEFAULT_PUSH_BRIDGE_PORT)):
            if leaf not in got:
                out.setdefault(port, p)
    return out


def pick_ports(svc) -> tuple:
    """The first (rojo, push bridge) pair from 34872/34873 upward, two at a time, that no
    project uses, so two games on one machine never share a port."""
    from foundry_coordinator import newgame as NG
    try:
        used = ports_in_use(svc)
    except Exception:                                            # noqa: BLE001
        raise GameError("the projects' ports could not be read; try again", "ports",
                        503) from None
    rojo, bridge = NG.DEFAULT_ROJO_PORT, NG.DEFAULT_PUSH_BRIDGE_PORT
    while rojo in used or bridge in used:
        rojo, bridge = rojo + 2, bridge + 2
        if bridge > 65535:
            raise GameError("no free Rojo and push bridge ports from 34872 up", "ports", 409)
    return rojo, bridge


def prefixes_in_use(svc) -> dict:
    out = {}
    for p, flat in _flat_settings(svc):
        for k, v in flat.items():
            if k.endswith(".env_prefix") and isinstance(v, str) and v:
                out.setdefault(v.upper(), p)
    return out


def seed_command(g: dict) -> str:
    parts = ["python -m foundry_coordinator new-game", f"--id {_q(g['id'])}",
             f"--name {_q(g['name'])}", f"--repo {_q(g['repo']) if g['repo'] else 'PASTE-THE-EMPTY-REPO-URL'}",
             f"--sync {g['studio_sync']}", f"--client {g['client']}",
             f"--assets {'on' if g['assets'] else 'off'}"]
    from foundry_coordinator import newgame as NG
    if g.get("rojo_port") and int(g["rojo_port"]) != NG.DEFAULT_ROJO_PORT:
        parts.append(f"--rojo-port {int(g['rojo_port'])}")
    if g.get("push_bridge_port") and int(g["push_bridge_port"]) != NG.DEFAULT_PUSH_BRIDGE_PORT:
        parts.append(f"--push-bridge-port {int(g['push_bridge_port'])}")
    if g.get("studio_only"):
        parts.append("--studio-only")
    for k, flag in (("test_universe_id", "--test-universe"), ("test_place_id", "--test-place"),
                    ("live_universe_id", "--live-universe"), ("live_place_id", "--live-place")):
        if g[k]:
            parts.append(f"{flag} {g[k]}")
    return " ".join(parts + ["--push"])


def given(svc, user: str) -> dict:
    """What the admin gave a user: agents (rows of Access -> Agent assignments for the user,
    count above 0) and slots (slot machines the user owns)."""
    out = {"agents": 0, "slots": 0, "enforce": False}
    try:
        al = svc.config_store.config.agent_leases
        out["enforce"] = bool(al.enforce)
        out["agents"] = sum(int(a.count) for a in al.assignments
                            if a.user and a.user == user and int(a.count) > 0)
    except Exception:                                            # noqa: BLE001
        pass
    try:
        from .owners import _explicit_projects, machine_owner
        cache = _explicit_projects(svc)
        out["slots"] = sum(1 for m in svc.machines.list() if m.get("kind") == "slot"
                           and machine_owner(svc, m, cache) == user)
    except Exception:                                            # noqa: BLE001
        pass
    return out


def _waits(g: dict) -> list:
    out = []
    if not g["agents"]:
        out.append("no agents assigned: an admin gives this user agents on Access -> Agent "
                   "assignments" + ("" if g["enforce"] else " (while enforce is off, every "
                                    "lease is granted)"))
    if not g["slots"]:
        out.append("no slots given: gates run on the owner's own workstation until an admin "
                   "gives this user slots")
    return out


async def _body(request: Request) -> dict:
    """The JSON body, refused past MAX_BODY before it is all read (NaN refused)."""
    import json as _json
    try:
        size = int(request.headers.get("content-length") or 0)
    except ValueError:
        raise GameError("bad content-length") from None
    if size > MAX_BODY:
        raise GameError("the request is too large", "too_large", 413)
    raw = b""
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_BODY:
            raise GameError("the request is too large", "too_large", 413)

    def _no_constant(c):
        raise ValueError(c)
    try:
        b = _json.loads(raw or b"{}", parse_constant=_no_constant)
    except ValueError:
        raise GameError("body must be JSON") from None
    if not isinstance(b, dict):
        raise GameError("body must be a JSON object")
    return b


def _open_games(svc, who: str) -> int:
    """Games made here that still belong to `who` and nobody deployed yet."""
    from .owners import owner_of
    st = svc.automation
    deployed = {r["project"] for r in st.projects() if r.get("deployed_rev")}
    return sum(1 for r in svc.db.query("SELECT project FROM new_games")
               if r["project"] not in deployed and owner_of(svc, r["project"]) == who)


def _roblox_projects(svc, s: dict) -> dict:
    """{project: its settings, flat} of every Roblox project the caller may see (v0.181.371,
    plan 6: a game card on top of EACH Roblox project): its settings say so, or a coordinator
    that runs it does (AU, a project of the command line)."""
    from foundry_automation import ROUTER_DOC
    from foundry_automation.document import flatten
    from foundry_automation.roblox_settings import has_table
    st = svc.automation
    may = None if _full(s) else set(s.get("projects") or [])
    try:
        said = set(svc.control.game_facts([]))
    except Exception:                                            # noqa: BLE001
        said = set()
    out: dict = {}
    for p in sorted({r["project"] for r in st.projects()} | said):
        if p == ROUTER_DOC or (may is not None and p not in may):
            continue
        try:
            row = st._draft_row(p) or st._latest(p)
            settings = ((row or {}).get("doc") or {}).get("settings") or {}
            if p in said or has_table(settings):
                out[p] = flatten(settings)
        except Exception:                                        # noqa: BLE001 (one bad draft)
            if p in said:
                out[p] = {}
    return out


def _rows(svc, s: dict) -> list:
    _ensure(svc.db)
    if _full(s):
        rows = svc.db.query("SELECT * FROM new_games ORDER BY created_ts DESC LIMIT 200")
    else:
        mine = [p for p in (s.get("projects") or [])][:500]
        rows = svc.db.query("SELECT * FROM new_games WHERE project IN (%s) ORDER BY created_ts "
                            "DESC LIMIT 200" % ",".join("?" * len(mine)), tuple(mine)) \
            if mine else []
    deployed = {r["project"] for r in svc.automation.projects() if r.get("deployed_rev")}
    from . import git_repos as GR
    from .owners import owners_snapshot
    try:
        lan = {x["project"]: x for x in GR.repos(svc)}
        mir: dict = {}
        for m in GR.mirrors(svc):
            mir.setdefault(m["project"], []).append(
                {k: m[k] for k in ("id", "kind", "remote_url", "last_sync_ts", "problems")})
    except Exception:                                            # noqa: BLE001
        lan, mir = {}, {}
    here = {r["project"] for r in rows}
    ex, _first = owners_snapshot(svc)
    # the other Roblox projects: made with the command line, or before this page (AU)
    rows = [{**r, "owner": ex.get(r["project"], ""), "made_here": True} for r in rows] + [
        {"project": p, "owner": ex.get(p, ""), "created_ts": None, "created_by": "",
         "repo": _no_login(str(f.get("workspace.clone_url") or "")),
         "studio_sync": str(f.get("roblox.studio_sync") or "rojo"), "studio_only": 0,
         "client": str(f.get("client.kind") or "kilo"), "assets": 1, "made_here": False}
        for p, f in _roblox_projects(svc, s).items() if p not in here]
    cards = _cards(svc, [r["project"] for r in rows])
    return [{**{k: r[k] for k in ("project", "owner", "created_ts", "created_by", "repo",
                                  "studio_sync", "studio_only", "client", "assets", "made_here")},
             "deployed": r["project"] in deployed,
             "git": ({k: lan[r["project"]][k] for k in ("server", "owner", "repo")}
                     if r["project"] in lan else None),
             "mirrors": mir.get(r["project"], []),
             "card": cards.get(r["project"], {})} for r in rows]


def _no_login(url: str) -> str:
    """A clone URL without a name or password in it."""
    return re.sub(r"^(https?://)[^/@]*@", r"\1", url)


CARD_KEYS = ("roblox.test_place_id", "roblox.test_universe_id", "roblox.live_universe_id",
             "roblox.never_publish_place_ids", "roblox.studio_sync", "roblox.asset_pipeline",
             "roblox.studio_import", "workspace.web_url", "workspace.single_workstation")


def _cards(svc, projects: list) -> dict:
    """v0.181.341 (gap audit item 32): what a game card shows beside the New game row: its
    settings (the draft, else the deployed revision), the machines given to it, its agent rows
    (its own and its owner's user row) and the leases it holds now. A piece that cannot be read
    is left out of every card; nothing here writes."""
    from foundry_automation.document import flatten
    out: dict = {p: {} for p in projects}
    st = svc.automation
    for p in projects:
        try:
            row = st._draft_row(p) or st._latest(p)
            flat = flatten(((row or {}).get("doc") or {}).get("settings") or {})
            out[p]["settings"] = {k: flat[k] for k in CARD_KEYS if k in flat}
        except Exception:                                        # noqa: BLE001
            pass
    try:
        for m in svc.machines.list():
            if m.get("project") in out:
                out[m["project"]].setdefault("machines", []).append(
                    {"name": m.get("name"), "kind": m.get("kind") or ""})
    except Exception:                                            # noqa: BLE001
        pass
    try:                                   # v0.181.371: the workstation that runs it now
        for p in projects:
            w = svc.machines.active(p)
            if w:
                out[p]["active_workstation"] = {"name": w["name"], "last_ts": w["last_ts"]}
    except Exception:                                            # noqa: BLE001
        pass
    try:                                   # and the kit version its coordinator reports
        for p, f in svc.control.game_facts([]).items():
            if p in out and "kit" in f:
                out[p]["kit"] = f["kit"]
    except Exception:                                            # noqa: BLE001
        pass
    from . import agent_leases as AL
    try:
        cfg = AL._cfg(svc)
        from .owners import owner_of
        have = set(AL.zero_free(svc, cfg, projects))
        for p in projects:
            own = owner_of(svc, p)
            out[p]["agents"] = [
                {"group": a.group, "count": a.count, "low_count": a.low_count,
                 "row": "project" if a.project else "user",
                 "share": bool(getattr(a, "share", False))}
                for a in cfg.assignments
                if (a.project and a.project == p) or (own and a.user and a.user == own)]
            out[p]["enforce"] = bool(cfg.enforce)
            out[p]["gets_agents"] = p in have       # the same verdict as the Inbox's
    except Exception:                                            # noqa: BLE001
        pass
    try:
        AL.ensure(svc.db)
        held: dict = {}
        for r in AL.live(svc.db):
            held[r["project"]] = held.get(r["project"], 0) + 1
        for p in projects:
            out[p]["leases"] = held.get(p, 0)
    except Exception:                                            # noqa: BLE001
        pass
    return out


@router.get(P)
@_guard
async def newgame_info(request: Request):
    s = _op(request)
    svc = _svc(request)
    from foundry_coordinator.newgame import CLIENTS, SYNC_MODES, kit_version
    try:
        kind = _may_make(request, s)
    except GameError:
        kind = ""
    me = creator(request, s) if kind else ""
    from .owners import _users, first_admin
    out = {"may_make": bool(kind), "admin": kind == "admin", "me": me,
           "first_admin": first_admin(svc) if kind == "admin" else "",
           "sync_modes": list(SYNC_MODES),
           "clients": list(CLIENTS), "kit_version": kit_version(),
           "games": await asyncio.to_thread(_rows, svc, s)}
    if kind == "admin":
        out["users"] = sorted(_users(svc))
    if kind:                               # v0.181.333 (D36): where a repo can be made
        try:
            from .git_servers import store_svc
            out["git_servers"] = [{"name": r["name"]} for r in store_svc(svc).list()
                                  if r.get("enrolled_ts")]
        except Exception:                                        # noqa: BLE001
            out["git_servers"] = []
    who = me or (first_admin(svc) if kind == "admin" else "")
    if kind and who:
        g = given(svc, who)
        out["given"] = {**g, "waits": _waits(g)}
    if kind:                               # v0.181.341: the roles' personas to pick from
        try:
            out["personas"] = await asyncio.to_thread(allowed_personas, svc, kind, me)
            out["roles"] = await asyncio.to_thread(role_defaults)
        except Exception:                                        # noqa: BLE001
            out["personas"], out["roles"] = [], {}
        if kind == "admin":                # a game made for a user picks from that user's list
            try:
                out["user_personas"] = await asyncio.to_thread(
                    _limited_users, svc, out.get("users") or [])
            except Exception:                                    # noqa: BLE001
                out["user_personas"] = {}
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


@router.post(P)
@_guard
async def newgame_make(request: Request):
    s = _op(request, mutate=True)
    svc = _svc(request)
    kind = _may_make(request, s)
    b = await _body(request)
    g = clean(b)
    me = creator(request, s)
    owner = me
    if kind == "admin" and "owner" in b:
        owner = str(b.get("owner") or "").strip().lower()
    elif "owner" in b and str(b.get("owner") or "").strip().lower() not in ("", me):
        raise GameError("a new game belongs to whoever makes it; an admin makes one for "
                        "someone else", "admin_only", 403)
    st = svc.automation
    actor = str(s.get("actor") or s.get("client_id") or "")[:80]
    if g["git_server"] and kind == "admin" and owner:
        # v0.181.339 (D47): the owner an admin typed is checked before the LAN repo, so a
        # typo never makes a Forgejo user (it is checked again under the locks below)
        from .owners import OwnerError, _check_user
        try:
            _check_user(svc, owner)
        except OwnerError as e:
            raise GameError(str(e), "bad_owner") from None
    fj = _lan_owner(svc, kind, me, owner, b, g) if g["git_server"] else ""
    # v0.181.340 (gap audit): ports no other game uses (checked again under the locks)
    if g["roles"]:                   # v0.181.341: only personas the creator may use
        # an admin making a game for a user picks from that user's personas (D45)
        who, as_kind = (owner, "user") if kind == "admin" and owner and owner != me and \
            await asyncio.to_thread(_is_user, svc, owner) else (me, kind)
        may = set(await asyncio.to_thread(allowed_personas, svc, as_kind, who))
        bad = sorted({v for v in g["roles"].values() if v not in may})
        if bad:
            raise GameError(f"personas you may not use (or that are not enabled): "
                            f"{', '.join(bad)}", "bad_roles", 403)
    # v0.181.367: a new game's automation never names a persona its owner may not use (D45)
    whose = owner if kind == "admin" and owner else me
    limits = (await asyncio.to_thread(_limited_users, svc, [whose])).get(whose) \
        if whose else None
    g["rojo_port"], g["push_bridge_port"] = await asyncio.to_thread(pick_ports, svc)

    def _make(doc, lan):
        from . import users as U
        from .owners import OwnerError, _check_user, _set_owner, clear_cache, first_admin
        with U.store_svc(svc)._wlock, st._lock:
            why = taken(svc, g["id"], ours=lan)
            if why:
                raise GameError(why + ": pick another id", "taken", 409)
            try:
                own = _check_user(svc, owner) if owner else ""
            except OwnerError as e:
                raise GameError(str(e), "bad_owner") from None
            try:
                taken_ports = ports_in_use(svc, skip=g["id"])
            except Exception:                                    # noqa: BLE001
                raise GameError("the projects' ports could not be read; try again", "ports",
                                503) from None
            for port in (g["rojo_port"], g["push_bridge_port"]):
                if port in taken_ports:
                    raise GameError(f"port {port} was just taken by {taken_ports[port]}: try "
                                    "again", "ports", 409)
            used = ids_in_use(svc)
            for k in ("test_place_id", "test_universe_id", "live_place_id", "live_universe_id"):
                if g[k] and g[k] in used:
                    raise GameError(f"{k} {g[k]} is already in {used[g[k]]}'s settings",
                                    "id_in_use", 409)
            from foundry_coordinator.newgame import default_env_prefix
            pre = default_env_prefix(g["id"]).upper()
            if pre in prefixes_in_use(svc):
                raise GameError(f"the id gives the env prefix {pre}, which "
                                f"{prefixes_in_use(svc)[pre]} uses: pick another id",
                                "taken", 409)
            if kind != "admin":
                who = own or first_admin(svc)
                n = _open_games(svc, who)
                if n >= MAX_OPEN:
                    raise GameError(f"you have {n} games nobody has deployed yet: remove one "
                                    "on this page, or ask an admin to deploy one", "too_many",
                                    429)
            cur = st.draft(g["id"], actor)
            try:
                res = st.save_draft(g["id"], doc, cur["etag"], actor)
                _ensure(svc.db)
                svc.db.execute("INSERT INTO new_games (project, owner, created_ts, created_by, "
                               "repo, studio_sync, studio_only, client, assets) VALUES "
                               "(?,?,?,?,?,?,?,?,?)",
                               (g["id"], own, time.time(), actor, g["repo"], g["studio_sync"],
                                int(g["studio_only"]), g["client"], int(g["assets"])))
                if own:
                    _set_owner(svc, "project", g["id"], own, actor)
            except BaseException:
                # v0.181.333: nothing of a half-made game stays (taken() said the id was free)
                for q in ("DELETE FROM automation_drafts WHERE project=?",
                          "DELETE FROM new_games WHERE project=?",
                          "DELETE FROM project_owners WHERE project=?"):
                    try:
                        svc.db.execute(q, (g["id"],))
                    except Exception:                            # noqa: BLE001
                        pass
                clear_cache()
                raise
            clear_cache()
            return own, res

    from foundry_coordinator import newgame as NG
    off: list = []
    facts: dict = {}

    def _work_inner():
        """Everything in one thread, so a dropped connection never stops it half way: the
        LAN repo (v0.181.333, D36) is made first (the draft holds its URL) and taken away
        again on any later refusal."""
        lan = None
        if g["git_server"]:
            lan = _make_lan_repo(svc, kind, me, owner, fj, g, actor)
            g["repo"] = lan["clone_url"]
        try:
            doc = draft_doc(g)
            if limits is not None:
                off[:] = NG.limit_personas(doc["settings"], limits)
            if lan:
                doc["settings"].setdefault("workspace", {}).update({
                    "git_hosting": "lan", "git_provider": "forgejo",
                    "clone_url": lan["clone_url"], "repo_key_secret": lan["secret"],
                    "ssh_host_key": lan["ssh_host_key"], "web_url": lan["web_url"],
                    "push_chunk_mb": 0})
            hard = st._hard_refusals(g["id"], st._normalise(g["id"], doc))
            if hard:                       # nothing is written for a refused draft
                raise GameError("the settings would hold " + "; ".join(
                    f"{e['path']}: {e['message']}" for e in hard[:3]), "invalid")
            own, res = _make(doc, lan)
            facts.update(NG.summary(doc["settings"]))    # what is on, what is still to set
        except BaseException:
            if lan:
                _undo_lan(svc, lan, g["id"])
            raise
        return lan, own, res

    def _work():
        if not g["git_server"]:
            return _work_inner()
        with _reserve(g["id"]):            # held in the thread, released when it is done
            return _work_inner()

    lan, own, res = await run_in_threadpool(_work)
    from .owners import first_admin
    who = own or first_admin(svc)
    gv = given(svc, who) if who else {"agents": 0, "slots": 0, "enforce": False}
    # v0.181.371 (plan 9.2): a user adds their own workstation; only an admin adds others
    of_user = bool(who) and await asyncio.to_thread(_is_user, svc, who)
    workstation = "an admin adds the workstation (Access -> Machines)" if not of_user else (
        "add your own workstation: below, or later on My account -> My machines"
        if who == me else f"{who} adds their own workstation (My account -> My machines), or an "
                          "admin adds one (Access -> Machines)")
    svc.db.log_event("info", "new_game", f"new game {g['id']} made by {actor} for "
                     f"{own or '(the first admin)'}")
    return JSONResponse({
        "project": g["id"], "owner": who, "draft_etag": res.get("etag"),
        "validation": res.get("validation"), "seed_command": seed_command(g),
        "studio_only": g["studio_only"], "on": facts["on"], "set": off + facts["set"], "git": lan and {
            k: lan[k] for k in ("server", "owner", "repo", "clone_url", "web_url", "secret")},
        "next": ([
            f"the repo {lan['owner']}/{lan['repo']} is on {lan['server']}, empty; its deploy key "
            f"is {g['id']}/{lan['secret']} on Access -> Secrets, which the owner's workstation "
            "installer uses (to seed by hand, add your own ssh key to your Forgejo account, or "
            "use that key)"] if lan else []) + [
            "seed the repo on the owner's workstation (git uses the owner's own access): "
            "the command below; it never writes into a repo that already has commits",
            "an admin reviews and deploys the first settings (Automation -> Settings); the "
            "TEST and LIVE ids, the coding client and the personas are an admin's to check",
            workstation,
            # v0.181.341 (plan 7.2): the secret names the game uses, and where they go
            f"the game's secrets go in group {g['id']}: ROBLOX_OPEN_CLOUD_KEY (the Open Cloud "
            "key, the name game.toml [secrets] open_cloud_key gives it)" + (
                "" if lan else ", and the repo's deploy key under the name an admin sets "
                "in workspace.repo_key_secret") + "; the owner adds them on My account -> My "
            "secrets, an admin on Access -> Secrets",
        ] + (["the game lives only in Studio: its Studio import comes before its first "
              "sprint"] if g["studio_only"] else []) + ([
            "slots an admin gives this game run on an admin's coordinator; a user's own "
            "workstation does not use slots yet"] if of_user else []) + [
            "the first sprint queue: the prompt below, with the design notes under it, goes to a "
            "coding session in the game's repo; its branch lands through Automation -> Repo "
            "changes, and each sprint is approved on Automation -> Queue"],
        # v0.181.371 (D11, plan 12.2)
        "queue_prompt": NG.queue_prompt(g["id"], g["name"] or g["id"],
                                        studio_sync=g["studio_sync"], assets=g["assets"],
                                        studio_only=g["studio_only"]),
        "mirror": g["mirror"],
        "given": {**gv, "waits": _waits(gv)}}, headers={"Cache-Control": "no-store"})


_RESERVED_LOCK = threading.Lock()
_RESERVING: set = set()


@contextlib.contextmanager
def _reserve(pid: str):
    """One make of a LAN repo per id at a time (v0.181.333): a second request for the same id
    is refused while the first runs."""
    with _RESERVED_LOCK:
        if pid in _RESERVING:
            raise GameError(f"{pid} is being made right now: pick another id", "taken", 409)
        _RESERVING.add(pid)
    try:
        yield
    finally:
        with _RESERVED_LOCK:
            _RESERVING.discard(pid)


def _lan_owner(svc, kind: str, me: str, owner: str, b: dict, g: dict) -> str:
    """The Forgejo user the repo goes under. A user's repo is under the Forgejo user of the
    same name, never anyone else's; an admin may pick one."""
    from .git_servers import store_svc
    row = store_svc(svc).get(g["git_server"])
    if not row or not row.get("enrolled_ts"):
        raise GameError(f"no enrolled git server {g['git_server']!r}", "no_server", 404)
    if kind == "admin":
        return str(b.get("git_owner") or "").strip() or owner or me or row["admin_user"]
    if str(b.get("git_owner") or "").strip() not in ("", me):
        raise GameError("a user's repo is made under their own Forgejo user (the same name as "
                        "here); an admin may choose another", "admin_only", 403)
    return me


def _make_lan_repo(svc, kind: str, me: str, owner: str, fj: str, g: dict, actor: str) -> dict:
    """v0.181.333 (D36): the repo and its deploy key on the LAN git server, made before the
    draft (so the draft holds its URL) and only after the cheap refusals."""
    from . import git_repos as GR
    why = taken(svc, g["id"])
    if why:
        raise GameError(why + ": pick another id", "taken", 409)
    if kind != "admin":
        from .owners import first_admin
        n = _open_games(svc, owner or me or first_admin(svc))
        if n >= MAX_OPEN:
            raise GameError(f"you have {n} games nobody has deployed yet: remove one on this "
                            "page, or ask an admin to deploy one", "too_many", 429)
    # D47 (v0.181.339): a missing Forgejo user is made only under the name of the Foundry user
    # the game is for (its owner, or who makes it); any other owner an admin types must exist,
    # so a typo never makes a stray user
    return GR.make_repo(svc, g["git_server"], fj, g["git_repo"], g["id"], actor,
                        make_user_ok=fj in {x for x in (owner, me) if x})


def _undo_lan(svc, lan: dict, project: str) -> None:
    from . import git_repos as GR
    # v0.181.339: the Forgejo user too, when this make created it (D47)
    left = GR.undo_made_repo(svc, lan["server"], lan["owner"], lan["repo"], project)
    if left:
        svc.db.log_event("warning", "new_game", f"new game {project} refused after its repo was "
                         "made; still to remove by hand: " + "; ".join(left))
        try:
            # v0.181.336 (gap audit): only the event log said it before
            svc.control.raise_alert(
                f"new_game_undo:{project}", "git_server", "warning",
                f"New game {project}: remove what was left on the git server",
                f"Making game {project} was refused after its repo was made on the LAN git "
                f"server, and taking it back did not finish. Still to remove by hand: "
                + "; ".join(left)[:600] + ". Then Forget the id on Access → Git servers if "
                "it should be free again.", {"project_id": project})
        except Exception:                                        # noqa: BLE001
            pass


def _own_game(svc, request: Request, s: dict, kind: str, project: str, does: str) -> None:
    """Stops a caller who is neither an admin nor the game's owner, and a key or session that is
    limited to other projects."""
    from .owners import owner_of
    if not ID_RE.match(project):
        raise GameError("no such game", "not_found", 404)
    if kind != "admin" and (owner_of(svc, project) != creator(request, s)
                            or project not in (s.get("projects") or [project])):
        raise GameError(f"only the game's owner or an admin {does}", "forbidden", 403)


@router.post(P + "/{project}/mirror")
@_guard
async def newgame_mirror(request: Request, project: str):
    """v0.181.333 (D34): the owner of a game whose repo was made on the LAN server ticks a
    GitHub push mirror: {remote_url, token_secret} (the token in the game's secret group).
    v0.181.371 (plan 12.2, "both" from the GitHub side): {kind: "pull", server, token_secret?}
    makes a copy of the game's own GitHub repo on the LAN server, under the owner's Forgejo
    user. The other end is the repo the game was made with, never an address from here."""
    from . import git_repos as GR
    s = _op(request, mutate=True)
    svc = _svc(request)
    kind = _may_make(request, s)
    _own_game(svc, request, s, kind, project, "sets up its mirror")
    b = await _body(request)
    actor = str(s.get("actor") or s.get("client_id") or "")[:80]
    if b.get("kind") == "pull":
        return await _lan_copy(svc, kind, creator(request, s), project, b, actor)
    if b.get("kind") not in (None, "", "push"):
        raise GameError("kind: push (the LAN repo to GitHub) or pull (GitHub to the LAN)")
    row = await run_in_threadpool(GR.repo_of, svc, project)
    if not row:
        raise GameError(f"{project}'s repo was not made on a LAN git server here; an admin sets "
                        "up other mirrors on Access -> Git servers", "no_repo", 400)
    _ensure(svc.db)
    ng = svc.db.query_one("SELECT created_ts FROM new_games WHERE project=?", (project,))
    if not ng or float(row["created_ts"]) < float(ng["created_ts"]) - 3600:
        raise GameError(f"{project}'s repo record is older than the game: an admin checks it on "
                        "Access -> Git servers", "no_repo", 409)
    m = await run_in_threadpool(
        GR.add_mirror, svc, row["server"], project, "push", row["owner"], row["repo"],
        str(b.get("remote_url") or ""), str(b.get("token_secret") or "").strip(), actor, True,
        b.get("big_ok") is True)
    return JSONResponse({"ok": True, "mirror": m}, headers={"Cache-Control": "no-store"})


async def _lan_copy(svc, kind: str, me: str, project: str, b: dict, actor: str) -> JSONResponse:
    """The pull mirror of a game's GitHub repo (newgame_mirror's kind "pull")."""
    from . import git_repos as GR
    from .owners import _explicit_projects
    _ensure(svc.db)
    ng = svc.db.query_one("SELECT repo FROM new_games WHERE project=?", (project,))
    if not ng or not str(ng["repo"] or "").startswith("https://"):
        raise GameError(f"{project} has no https GitHub repo on this page: an admin sets up other "
                        "mirrors on Access -> Git servers", "no_repo", 400)
    if await run_in_threadpool(GR.repo_of, svc, project):
        raise GameError(f"{project}'s repo is already on a LAN git server", "no_repo", 409)
    g = {"git_server": str(b.get("server") or "").strip()}
    owner = (await run_in_threadpool(_explicit_projects, svc)).get(project, "")
    fj = _lan_owner(svc, kind, me, owner, b, g)
    m = await run_in_threadpool(
        GR.add_mirror, svc, g["git_server"], project, "pull", fj,
        # a user's copy has the game's own name: one per game, never a repo name of their choice
        (str(b.get("repo") or "").strip() if kind == "admin" else "") or project, ng["repo"],
        str(b.get("token_secret") or "").strip(), actor, True, False,
        fj in {x for x in (owner, me) if x})
    return JSONResponse({"ok": True, "mirror": m}, headers={"Cache-Control": "no-store"})


@router.post(P + "/{project}/mirror/{mid}/draft")
@_guard
async def newgame_mirror_draft(request: Request, project: str, mid: int):
    """v0.181.339: the game's owner (or an admin) puts a mirror's Git hosting keys into the
    game's draft ("Put into draft"); a deployed game's settings change only when it deploys."""
    from . import git_repos as GR
    from .git_servers import GitServerError
    s = _op(request, mutate=True)
    svc = _svc(request)
    kind = _may_make(request, s)
    _own_game(svc, request, s, kind, project, "changes its draft")
    actor = str(s.get("actor") or s.get("client_id") or "")[:80]
    try:
        r = await run_in_threadpool(GR.put_in_draft, svc, mid, project, actor)
    except GitServerError as e:
        raise GameError(str(e), e.code, e.status) from None
    return JSONResponse(r, headers={"Cache-Control": "no-store"})


@router.delete(P + "/{project}/mirror/{mid}")
@_guard
async def newgame_mirror_stop(request: Request, project: str, mid: int):
    """v0.181.333: the game's owner (or an admin) stops one of the game's mirrors."""
    from . import git_repos as GR
    s = _op(request, mutate=True)
    svc = _svc(request)
    kind = _may_make(request, s)
    _own_game(svc, request, s, kind, project, "stops its mirror")
    actor = str(s.get("actor") or s.get("client_id") or "")[:80]
    r = await run_in_threadpool(GR.remove_mirror, svc, mid, actor, project)
    return JSONResponse(r, headers={"Cache-Control": "no-store"})


@router.delete(P + "/{project}")
@_guard
async def newgame_remove(request: Request, project: str):
    """Remove a game made here that nobody deployed yet: its draft, its row and its owner.
    Its owner or an admin may; a deployed project stays (an admin's to retire)."""
    s = _op(request, mutate=True)
    svc = _svc(request)
    kind = _may_make(request, s)
    if not ID_RE.match(project):
        raise GameError("unknown game", "not_found", 404)
    actor = str(s.get("actor") or s.get("client_id") or "")[:80]

    def _may_go(st):
        from .owners import first_admin, owner_of
        _ensure(svc.db)
        if not svc.db.query_one("SELECT 1 AS x FROM new_games WHERE project=?", (project,)):
            raise GameError("unknown game", "not_found", 404)
        if kind != "admin":
            me = creator(request, s)
            if owner_of(svc, project) != (me or first_admin(svc)):
                raise GameError("unknown game", "not_found", 404)
        if st._latest(project):
            raise GameError(f"{project} was deployed: an admin retires it", "deployed", 409)

    def _rm():
        from . import owner_chat, users as U
        from .owners import clear_cache
        st = svc.automation
        _may_go(st)
        owner_chat.project_gone(svc, project)          # v0.181.428: its Owner's chat, memory and log; first,
        with U.store_svc(svc)._wlock, st._lock:        # so that the game can be removed again when this fails
            _may_go(st)
            svc.db.execute("DELETE FROM automation_drafts WHERE project=?", (project,))
            svc.db.execute("DELETE FROM new_games WHERE project=?", (project,))
            svc.db.execute("DELETE FROM project_owners WHERE project=?", (project,))
            st._audit(project, actor, "new_game_removed")
            clear_cache()
    await run_in_threadpool(_rm)
    svc.db.log_event("info", "new_game", f"new game {project} removed by {actor}")
    kept = []
    try:                                   # v0.181.333: a LAN repo may already hold work
        from . import git_repos as GR
        lan = await run_in_threadpool(GR.repo_of, svc, project)
        if lan:
            kept.append(f"its repo {lan['owner']}/{lan['repo']} on {lan['server']} stays, with "
                        f"its mirrors and its deploy key ({project}/{GR.DEPLOY_KEY_SECRET} on "
                        "Access -> Secrets): an admin deletes them if nobody wants them")
    except Exception:                                            # noqa: BLE001
        pass
    return JSONResponse({"ok": True, "removed": project, "kept": kept},
                        headers={"Cache-Control": "no-store"})


# ------------------------------------------------------------------------------- page

@router.get("/ui/newgame")
async def newgame_page():
    from pathlib import Path
    return FileResponse(Path(__file__).parent / "ui" / "static" / "newgame.html",
                        media_type="text/html", headers={
        "Cache-Control": "no-store",
        "Content-Security-Policy": "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                                   "style-src 'self' 'unsafe-inline'; connect-src 'self'; "
                                   "frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
        "X-Content-Type-Options": "nosniff", "Referrer-Policy": "same-origin"})
