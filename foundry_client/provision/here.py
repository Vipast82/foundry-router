"""What this PC's own Foundry settings say about its tools (v0.181.435): where the client was told
a program is, which version of the Studio MCP server the coordinator and the coding clients start,
whether Foundry runs here already, and what of it runs now.

The Setup page hands over the client's settings and the manager's states; `foundry-client
provision` reads client.toml itself. Reading only, and every read goes through the Runner. Of a
coding client's file only the server's version and the file's name are kept, never its command,
an address or a key.
"""
from __future__ import annotations

import json
import re
import time
import tomllib
from dataclasses import dataclass, field

MCP_PACKAGE = "@chrrxs/robloxstudio-mcp"
MCP_PROGRAM = "robloxstudio-mcp"
OWN = "Foundry's own release"                # the "file" of a version that is in Foundry's code
VERSION = re.compile(r"^\d+\.\d+\.\d+$")
HEARTBEAT_FRESH_S = 600.0                    # as components.py: an older one says nothing
# the parts of the stack that use the tools, and how a sentence names them
USERS = {"coordinator": "the coordinator", "kilo": "the Kilo server",
         "opencode": "the OpenCode server", "rojo": "Rojo", "blender": "Blender"}
QUIET = ("stopped", "waiting")               # the manager's states in which nothing is alive
STATE_DIR = "~/.foundry-coordinator"         # the client's own default (config.py)
# the client's ports; a settings file with an OpenCode table that names none keeps the old one
# (config.py, _keep_legacy_opencode_port)
PORTS = {"kilo": 4096, "opencode": 4120}
OPENCODE_LEGACY_PORT = 4097
TOO_BIG = 2_000_000                          # characters: no settings file is as long as that
# a deeply nested file ends in a RecursionError
UNREADABLE = (OSError, ValueError, KeyError, RecursionError)


@dataclass
class Here:
    paths: dict = field(default_factory=dict)        # component id -> the client's own setting
    # who starts the Studio MCP server: {"who", "file", "version" ("" = not fixed), "how": npx |
    # program | own (this release's own version)}
    mcp: list = field(default_factory=list)
    mcp_errors: list = field(default_factory=list)   # files that could not be read
    runs: dict = field(default_factory=dict)         # {} = Foundry has not run here yet
    running: dict = field(default_factory=dict)      # component -> how to name it
    unsure: dict = field(default_factory=dict)       # why it cannot be told (busy; {} = it can)
    sessions: str = ""                               # "2 session(s) working"
    game: str = ""
    problem: str = ""                                # the settings could not be read
    # an installer's own run: it installs what the manifest names, whatever npx could bring
    installing: bool = False
    # how a person gets a tool changed that is in use ("" = on the page: Status, then again)
    way: str = ""


def read(r, cfg: dict | None = None, states: dict | None = None, runs_now: bool = True) -> Here:
    """`cfg`: the client's settings (None: client.toml, through the Runner). `states`: the
    manager's {component: (state, detail)}, when a client is asked. `runs_now` False: what runs
    is not asked."""
    h = Here()
    if runs_now:
        h.running, h.unsure = busy(r, cfg, states)
    if cfg is None and _as_root(r):              # never a program a person's file names
        return h
    if cfg is None:
        cfg, h.problem = _load(r)
    if not cfg:                                  # no settings: nothing names a program
        return h
    comps = _d(cfg.get("components"))
    ws = _d(cfg.get("workspace"))
    for n in ("kilo", "opencode", "rojo", "blender"):
        p = _d(comps.get(n)).get("path")
        if isinstance(p, str) and p.strip():
            h.paths[n] = expand(r, p.strip())
    h.game = expand(r, _s(ws.get("game")))
    h.runs = _runs(r, cfg, comps, ws)
    _mcp(r, h, cfg, comps, ws)
    return h


def _as_root(r) -> bool:
    """Linux: root at work for somebody else (sudo, pkexec, the installer's machine steps)."""
    return r.os != "windows" and r.is_admin() and not (
        r.home() == "/root" and _config_path(r).startswith("/root/"))


def _d(v) -> dict:
    return v if isinstance(v, dict) else {}


def _s(v) -> str:
    return v if isinstance(v, str) else ""


def expand(r, path: str) -> str:
    """~ and %NAME% / $NAME / ${NAME}, with the Runner's home and environment."""
    if path == "~" or path.startswith(("~/", "~\\")):
        path = _home(r) + path[1:]
    return re.sub(r"%([^%\s]+)%|\$\{(\w+)\}|\$(\w+)",
                  lambda m: r.env(m.group(1) or m.group(2) or m.group(3)) or m.group(0), path)


def _config_path(r) -> str:
    """Where client.toml is (foundry_client.config.config_path)."""
    p = r.env("FOUNDRY_CLIENT_CONFIG")
    if p:
        return p
    if r.os == "windows":
        return (r.env("APPDATA") or r.home() + "/AppData/Roaming") + "/FoundryClient/client.toml"
    return (r.env("XDG_CONFIG_HOME") or r.home() + "/.config") + "/foundry-client/client.toml"


def _home(r) -> str:
    """The home folder `~` stands for in the settings: root may be handed another user's file."""
    end = "/.config/foundry-client/client.toml"
    p = r.env("FOUNDRY_CLIENT_CONFIG")
    return p[:-len(end)] if r.os != "windows" and p.endswith(end) and p != end else r.home()


def _load(r) -> tuple:
    """client.toml as (table, ""); (None, "") when there is none, (None, why) when it cannot be
    read."""
    p = _config_path(r)
    try:
        return (tomllib.loads(_text(r, p).lstrip("\ufeff")) if r.exists(p) else None), ""
    except UNREADABLE as e:
        return None, f"the Foundry Client's settings could not be read ({type(e).__name__})"


def _text(r, path: str) -> str:
    t = r.read_text(path, TOO_BIG + 1)           # (never the whole of a file that is longer)
    if len(t) > TOO_BIG:
        raise ValueError("too long for a settings file")
    return t


def _state_dir(r, cfg: dict) -> str:
    return expand(r, _s(_d(cfg.get("client")).get("state_dir")) or STATE_DIR).rstrip("/\\")


def _has_run(r, state: str) -> bool:
    """A coordinator has worked with this state folder. (Settings and a checkout alone are what an
    installer writes first, before it installs the tools.)"""
    return any(r.exists(f"{state}/{f}") for f in ("coordinator.heartbeat", "coordinator.sqlite"))


def _on(comps: dict, name: str, default: bool) -> bool:
    v = _d(comps.get(name)).get("enabled")
    return v if isinstance(v, bool) else default


def _runs(r, cfg: dict, comps: dict, ws: dict) -> dict:
    lane = _d(cfg.get("lane"))
    if lane.get("enabled") is True and _s(lane.get("root")):
        kind, tree = "slot", expand(r, _s(ws.get("deploy")))
    else:
        deploy, profiles = expand(r, _s(ws.get("deploy"))), expand(r, _s(ws.get("profiles")))
        there = r.exists(deploy + "/foundry_coordinator") if deploy else \
            bool(profiles) and r.exists(profiles)
        if not there or not _on(comps, "coordinator", True) or not _has_run(r, _state_dir(r, cfg)):
            return {}
        kind, tree = "workstation", deploy
    projects = sorted(_d(ws.get("projects"))) or ([ws["project"]] if _s(ws.get("project")) else [])
    return {"kind": kind, "checkout": tree, "version": _tree_version(r, tree),
            "router": _s(_d(cfg.get("client")).get("backend_url")), "projects": projects,
            "game": expand(r, _s(ws.get("game")))}


def _tree_version(r, tree: str) -> str:
    try:
        m = re.search(r'^__version__\s*=\s*["\']([^"\']+)', _text(
            r, tree + "/foundry_router/__init__.py"), re.M) if tree else None
    except UNREADABLE:
        return ""
    return m.group(1) if m else ""


def sentence(h: Here) -> str:
    """One line for the page and the command ('' when Foundry does not run here yet)."""
    w = h.runs
    if not w:
        return ""
    what = "works as a Studio slot" if w["kind"] == "slot" else "already runs Foundry"
    return (f"This PC {what}" + (f" v{w['version']}" if w["version"] else "")
            + (f" from {w['checkout']}" if w["checkout"] else "")
            + (f", for {', '.join(w['projects'])}" if w["projects"] else "") + ".")


# ------------------------------------------------------------------------------- what runs now

def why_unsure(unsure: dict, cid: str = "") -> str:
    """Why it cannot be told whether the tool `cid` is in use ('' = it can). Rojo and Blender use
    no tool but themselves; the others count for every tool."""
    return next((unsure[k] for k in ("", "coordinator", "kilo", "opencode", cid) if unsure.get(k)), "")


def busy(r, cfg: dict | None = None, states: dict | None = None) -> tuple[dict, dict]:
    """({component: how to name it} that runs now, {component: why that cannot be told for sure},
    "" = all of them). The one place that says so: the page, the command and the elevated helper
    all ask here. What the manager says and what this PC shows are both taken; one of them is
    enough. `states`: {component: (state, detail, why it cannot run at all or "")}."""
    why = ""
    if cfg is None:
        cfg, bad = _load(r)
        if bad:
            why = bad + ", so it cannot be told what of Foundry runs on this PC now. Put that file " \
                        "right (or start the Foundry Client, which says what is wrong with it)"
        elif cfg is None:
            if not _has_run(r, expand(r, STATE_DIR)):
                return {}, {}                    # Foundry is not on this PC: nothing of it runs
            why = "Foundry has run on this PC, but the Foundry Client's settings are not here, so " \
                  "it cannot be told what of it runs now. Start the Foundry Client once"
    cfg = cfg or {}
    comps = _d(cfg.get("components"))
    out: dict = {}
    alive, port_open = getattr(r, "pid_alive", None), getattr(r, "port_open", None)
    try:
        beat = _state_dir(r, cfg) + "/coordinator.heartbeat"
        hb = json.loads(_text(r, beat)) if r.exists(beat) else {}
        if alive and time.time() - float(hb.get("ts") or 0) < HEARTBEAT_FRESH_S and \
                alive(hb.get("pid")):
            out["coordinator"] = USERS["coordinator"]
    except (*UNREADABLE, TypeError, AttributeError) as e:
        why = why or f"the coordinator's heartbeat file could not be read ({type(e).__name__}), so " \
                     "it cannot be told whether the coordinator runs now. Stop it (Foundry Client, " \
                     "Status)"
    for n, (state, *_) in (states or {}).items():
        if n in USERS and state in ("running", "starting", "unhealthy"):
            out[n] = USERS[n]
    for n, usual in PORTS.items():
        own = comps.get(n)
        port = _d(own).get("port", OPENCODE_LEGACY_PORT if n == "opencode" and isinstance(own, dict)
                           else usual)
        # (also one that is switched off: it may run on from before)
        if n not in out and port_open and (isinstance(own, dict) or n == "kilo") and \
                isinstance(port, int) and port_open(port):
            out[n] = USERS[n]
    unsure = {"": why} if why else {}
    for n, (state, detail, *no) in (states or {}).items():
        if n in USERS and n not in out and state not in QUIET and not (no and no[0]):
            unsure[n] = f"{USERS[n]} is in the state {state or 'not known'}" \
                        f"{' (' + detail + ')' if detail else ''}, so it cannot be told whether it " \
                        "still runs. Stop it (Foundry Client, Status)"
    return out, unsure


# ------------------------------------------------------------------------------- the MCP server

def _mcp(r, h: Here, cfg: dict, comps: dict, ws: dict) -> None:
    def add(who: str, file: str, command) -> None:
        got = started(command)
        if got:
            h.mcp.append({"who": who, "file": file, **got})

    if h.runs.get("kind") == "workstation":
        own = _d(_d(comps.get("coordinator")).get("env")).get("FOUNDRY_MCP_COMMUNITY")
        if own:
            try:
                add("the coordinator", "the coordinator's environment", json.loads(own))
            except (TypeError, ValueError, RecursionError):
                h.mcp_errors.append("the coordinator's FOUNDRY_MCP_COMMUNITY")
        elif h.runs["checkout"]:
            f = h.runs["checkout"] + "/foundry_coordinator/mcp_stdio.py"
            try:
                m = re.search(r'^COMMUNITY_PACKAGE\s*=\s*"([^"]+)"', _text(r, f), re.M)
            except UNREADABLE:
                m = None
            if m:
                add("the coordinator", OWN, ["npx", m.group(1)])
            else:
                h.mcp_errors.append("the coordinator's checkout")
        else:                                    # it runs the client's own code: this release
            h.mcp.append({"who": "the coordinator", "file": OWN,
                          "version": "", "how": "own"})
    wss = {_s(ws.get("project")): ws}
    for pid, own in _d(ws.get("projects")).items():
        if pid != _s(ws.get("project")) and isinstance(own, dict):
            wss[pid] = own
    for pid, w in wss.items():
        game = expand(r, _s(w.get("game")))
        kilo = expand(r, _s(w.get("kilo_config"))) or (game + "/kilo.jsonc" if game else "")
        folder = re.sub(r"[/\\][^/\\]*$", "", kilo)
        tag = f" ({pid})" if pid and len(wss) > 1 else ""
        files = []
        if _on(comps, "kilo", True):
            files.append(("Kilo", [r.home() + "/.config/kilo/kilo.jsonc",
                                   r.home() + "/.config/kilo/kilo.json"], [kilo]))
        if _on(comps, "opencode", False):
            files.append(("OpenCode", [], [folder + "/opencode.jsonc", folder + "/opencode.json"]
                          if folder else []))
        for who, global_, project in files:
            servers: dict = {}
            where: dict = {}
            for p in global_ + [x for x in project if x]:
                for name, srv in _servers(r, h, p).items():
                    servers[name] = {**servers.get(name, {}), **srv}
                    if "command" in srv:
                        where[name] = ("Kilo's own " if p in global_ else "") + \
                            re.split(r"[/\\]", p)[-1] + tag
            for name, srv in servers.items():
                if srv.get("enabled") is False or srv.get("disabled") is True:
                    continue
                add(who + tag, where.get(name, ""), srv.get("command"))


def _servers(r, h: Here, path: str) -> dict:
    """The `mcp` servers of a kilo.jsonc / opencode.jsonc ({} when the file is not there)."""
    name = re.split(r"[/\\]", path)[-1]
    try:
        if not r.exists(path):
            return {}
        from foundry_automation import jsonc          # not there in a bare copy of this folder
        d = jsonc.parse(_text(r, path))
    except (*UNREADABLE, ImportError):
        if name not in h.mcp_errors:
            h.mcp_errors.append(name)
        return {}
    mcp = _d(_d(d).get("mcp"))
    if isinstance(mcp.get("servers"), dict):          # OpenCode 2.x form
        mcp = {**{k: v for k, v in mcp.items() if k != "servers"}, **mcp["servers"]}
    return {k: v for k, v in mcp.items() if isinstance(v, dict)}


def started(command) -> dict:
    """{"version", "how"} of the community Studio MCP server in an argv; {} when it starts
    something else, or the server of another machine (a slot's, through ssh or docker)."""
    words = [str(x) for x in command] if isinstance(command, list) else []
    stems = [re.sub(r"\.(exe|cmd|bat|ps1)$", "", re.split(r"[/\\]", w)[-1].lower()) for w in words]
    if "ssh" in stems[:1] or "docker" in stems[:1]:
        return {}
    for i, w in enumerate(words):
        if w == MCP_PACKAGE or w.startswith(MCP_PACKAGE + "@"):
            v = w[len(MCP_PACKAGE) + 1:]
            return {"version": v if VERSION.match(v) else "", "how": "npx"}
        if stems[i] == MCP_PROGRAM and "npx" not in stems[:i]:
            return {"version": "", "how": "program"}
    return {}
