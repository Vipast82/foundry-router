"""Client settings (client.toml). No secrets here: they live in the OS keyring
(secrets.py) and are injected into a component's environment when it starts."""
from __future__ import annotations
import foundry_platform as _plat

import copy
import os
import re
import shutil
import tempfile
import time
import tomllib
from pathlib import Path
from typing import Any

import tomli_w

from foundry_automation.agent_backends import OPENCODE, OPENCODE_LEGACY_PORT
from foundry_platform import keys as KEYS

from . import APP_ID

OWNER_KEY = "FOUNDRY_OWNER_KEY"      # owner_agent.py KEY_ENV: for a program the owner starts
OWNER_KEYS = (OWNER_KEY, "FOUNDRY_OWNER_KEY_CHAT")      # ... and CHAT_KEY_ENV

# "opencode" (v0.181.247): an OpenCode server beside Kilo, off by default (agent_backends.py)
COMPONENTS = ("kilo", "opencode", "coordinator", "supervisor", "rojo", "blender", "acestep-music",
              "stable-audio", "kokoro-tts", "chatterbox-tts")

# optional service components (Team Lead 5): local programs a sprint's needs can ask the
# client to start. Off by default and with no program set; a server that only runs on
# another machine (the audio MCPs on the GPU host) is probed, never managed.
SERVICE_COMPONENTS = ("blender", "acestep-music", "stable-audio", "kokoro-tts", "chatterbox-tts")
# components a service tab / chat may switch on or off (enabled in client.toml)
TOGGLE_COMPONENTS = ("rojo",) + SERVICE_COMPONENTS

# components that earlier versions managed; a settings file that still has one is cleaned on load
RETIRED_COMPONENTS = ("media",)       # Kilo spawns the media adapter itself (stdio MCP)

DEFAULTS: dict[str, Any] = {
    "client": {
        "backend_url": "http://127.0.0.1:11435",      # the Foundry router (backend host)
        "state_dir": "~/.foundry-coordinator",         # coordinator state, logs
        "api_port": 47811,                              # local settings page / API (127.0.0.1)
        "open_settings_on_start": False,
        "unhealthy_restart_seconds": 300,               # a component unhealthy this long is restarted (0 = never)
        "safe_restart_max_wait_minutes": 60,            # a pending safe-point restart warns after this
        "update_check": True,                           # look for a newer release
        # v0.181.361: a repository other than this default wins over the router's release
        # source list (release_source.py)
        "update_repo": "Vipast82/foundry-router",
        # v0.181.361: the router's https address and its certificate's SHA-256. With both set the
        # release source list is read there, and only then may it name a LAN copy (backend_url is
        # usually plain http). Setup fills them when it enrols over https
        "router_https": "",
        "router_fingerprint": "",
        # v0.181.257 (selfupdate.py): how often the release check runs, whether a newer
        # release is installed on its own (pause new sessions, wait for a gap, move the deploy
        # checkout, restart the coordinator and the client), and how long the gap may take
        "update_check_minutes": 60,
        "auto_update": False,
        "update_gap_max_minutes": 60,
        # v0.181.414 (cleanup.py): remove the copies of the coordinator's database that updates
        # made, beyond the newest so many
        "clean_update_backups": False,
        "keep_update_backups": 2,
        # router relay (relay.py): heartbeat + stack actions for the operator chat.
        # router_key names the keyring entry holding the router key (operator scope).
        # The one switch the relay obeys (v0.181.295: the settings page wrote a dead
        # `client.relay`; migrate() takes an old file's copy away)
        "relay_enabled": True,
        "router_key": "FOUNDRY_CLIENT_KEY",
        # where secrets live (secrets.py): auto = the OS keyring when one works, else a
        # mode-600 file; file = always the file (a Linux LXC with no desktop, D-L5)
        "secret_store": "auto",
        "secrets_file": "",                             # empty = <config dir>/secrets.json
    },
    "workspace": {
        "game": "",                                     # e.g. C:/Roblox/AnimalUprising
        "profiles": "",                                 # coordinator profiles dir (projects/)
        "deploy": "",                                   # coordinator release checkout, if any
        # B1 (v0.181.300): the Python environment holding the deploy checkout, which an
        # installed (frozen) client runs the coordinator and supervisor from; empty = the
        # workstation layout's <root>/venv beside workspace.deploy (or its .venv / venv)
        "venv": "",
        "kilo_config": "",                              # kilo.jsonc (empty = <game>/kilo.jsonc)
        "project": "",                                  # coordinator project id (empty = the only one)
        # several projects on one install (foundry_client/workstation.py): {id = {game,
        # kilo_config}} per project; the fields above stay the default project's
        "projects": {},
        # v0.181.434: where projects go that the operator chat makes (empty = foundry-projects
        # beside the game folder)
        "new_projects": "",
    },
    # resource watch (resources.py): free RAM + the development / testing jobs the stack runs
    "resources": {"enabled": True, "interval_seconds": 60, "low_ram_gb": 2, "auto_stop": True,
                  # item 6: Kilo over this (its whole tree) with free RAM under that:
                  # a safe-point restart of Kilo (0 = never)
                  "kilo_restart_gb": 6, "kilo_restart_free_gb": 4,
                  # v0.181.256: the same for the OpenCode server
                  "opencode_restart_gb": 6, "opencode_restart_free_gb": 4,
                  "limits": {"training": {"gb": 6, "minutes": 120},
                             "studio_check": {"gb": 3, "minutes": 240},
                             "gate_ps1": {"gb": 2, "minutes": 90},
                             "lune": {"gb": 2, "minutes": 60},
                             "blender_build": {"gb": 8, "minutes": 120},
                             "rojo_build": {"gb": 2, "minutes": 20},
                             "pytest": {"gb": 4, "minutes": 60},
                             "repo_script": {"gb": 2, "minutes": 120}}},
    # Studio auto-reopen (studio.py): off by default; the TEST place only
    "studio": {"auto_reopen": False, "place_id": 0, "universe_id": 0, "title_match": "",
               "never_place_ids": [], "idle_minutes": 2, "max_wait_minutes": 10,
               "max_per_hour": 2, "rojo_auto_sync": True,
               # v0.181.344 (D58): the Studio MCP relay a Windows slot's gate and sessions
               # reach Studio through (mcp_relay.py); off by default
               "mcp_relay": False, "mcp_relay_port": 0, "mcp_relay_file": "",
               # v0.181.345: one more account allowed to read the relay file (a SID; slot.ps1
               # sets the slot's upkeep account, whose lanes' Kilo reaches Studio through it)
               "mcp_relay_reader": ""},
    "components": {
        # hostname: the address `kilo serve` / `opencode serve` binds (one of LANE_LISTEN);
        # components.py used 127.0.0.1 when unset, so the default is that same address
        "kilo": {"enabled": True, "path": "", "port": 4096, "hostname": "127.0.0.1", "args": [],
                 "env": {"KILO_DISABLE_EXTERNAL_SKILLS": "true"},
                 "secrets": ["KILO_SERVER_PASSWORD"], "safe_restart": True},
        # OpenCode (`opencode serve`, 2.x or 1.x): off by default. cwd = the project folder it
        # serves by default (empty = workspace.game); every request names its folder anyway.
        # env keeps Claude Code files, outside skills and auto-update out (agent_backends).
        # port: 4120 since v0.181.303 (outside the 4097-4116 a Kilo daemon / console scans);
        # a settings file made before keeps 4097 (load, _keep_legacy_opencode_port)
        "opencode": {"enabled": False, "path": "", "port": OPENCODE.default_port,
                     "hostname": "127.0.0.1",
                     "cwd": "", "args": [],
                     "env": {"OPENCODE_DISABLE_EXTERNAL_SKILLS": "true",
                             "OPENCODE_DISABLE_CLAUDE_CODE_SKILLS": "true",
                             "OPENCODE_DISABLE_CLAUDE_CODE": "true",
                             "OPENCODE_DISABLE_AUTOUPDATE": "true",
                             "OPENCODE_DISABLE_FREE_MODELS": "true"},
                     "secrets": ["OPENCODE_SERVER_PASSWORD", "FOUNDRY_KEY_OPENCODE"],
                     "safe_restart": True},
        "coordinator": {"enabled": True, "poll_seconds": 3, "args": [],
                        "env": {"KILO_DISABLE_EXTERNAL_SKILLS": "true"},
                        "secrets": ["KILO_SERVER_PASSWORD", "FOUNDRY_COORDINATOR_KEY"],
                        "safe_restart": True, "after": ["kilo"]},
        "supervisor": {"enabled": True, "args": [], "env": {}, "secrets": [],
                       "after": ["coordinator"]},
        "rojo": {"enabled": False, "path": "", "project": "", "port": 34872, "args": [],
                 "env": {}, "secrets": []},
        # blender: the Blender program (path) with the blender-mcp add-on enabled; port is the
        # add-on's socket (BLENDER_PORT, default 9876). The socket only opens after "Connect"
        # in Blender's side panel, so the client does not health-check it (a started Blender
        # that is not connected shows as running; the MCP probe reports the socket).
        "blender": {"enabled": False, "path": "", "cwd": "", "port": 9876, "args": [],
                    "env": {}, "secrets": []},
        "acestep-music": {"enabled": False, "path": "", "cwd": "", "port": 0, "args": [],
                          "env": {}, "secrets": []},
        "stable-audio": {"enabled": False, "path": "", "cwd": "", "port": 0, "args": [],
                         "env": {}, "secrets": []},
        "kokoro-tts": {"enabled": False, "path": "", "cwd": "", "port": 0, "args": [],
                       "env": {}, "secrets": []},
        "chatterbox-tts": {"enabled": False, "path": "", "cwd": "", "port": 0, "args": [],
                           "env": {}, "secrets": []},
    },
    # Distributed Foundry phase b (lane.py): this machine holds lanes for the coordinator on
    # another machine (the slot profile). Off: nothing below is used and no /api/lane route
    # answers. root = the lane stores and worktrees; secrets_file = where the lane token and
    # the kilo / opencode passwords are written at each start (a tmpfs on a slot), read by the
    # coordinator over ssh; listen = the address this API binds (0.0.0.0 inside a container,
    # whose port compose publishes on the slot host's 127.0.0.1 only).
    "lane": {"enabled": False, "root": "", "secrets_file": "", "listen": "127.0.0.1"},
    # v0.181.407 (router_watch.py): who hears it when the router does not answer. The password of
    # the mail account is the credential store's ROUTER_DOWN_MAIL_PASSWORD, never here
    "router_down": {"enabled": True, "minutes": 10, "mail": False, "server": "",
                    "security": "tls", "port": 465, "user": "", "sender": "", "to": "",
                    "max_per_hour": 6},
    # v0.181.435 (claude_sessions.py): Claude Code's session files on this PC, for the training
    # data on the router. Settled files only, in small steps. key = the credential store's name of
    # the router key (orchestration scope)
    "claude_sessions": {"enabled": False, "folder": "", "every_hours": 6, "minutes": 10, "mb": 300,
                        "quiet_hours": 24, "key": "FOUNDRY_COORDINATOR_KEY"},
}

LANE_LISTEN = ("127.0.0.1", "0.0.0.0", "::1", "::")


def project_workspace(cfg: dict, project: str = "") -> dict:
    """The workspace of one project: the default fields (workspace.game, kilo_config, ...)
    for the default project or an unknown id, and [workspace.projects.<id>] laid over them for
    another project of this install. A settings file without projects reads as before."""
    ws = dict(cfg.get("workspace") or {})
    projects = ws.get("projects") if isinstance(ws.get("projects"), dict) else {}
    if project and project != ws.get("project") and isinstance(projects.get(project), dict):
        own = projects[project]
        ws = {**ws, "game": own.get("game") or ws.get("game") or "",
              "kilo_config": own.get("kilo_config") or "", "project": project}
    return ws


def config_dir() -> Path:
    if _plat.is_windows():
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "FoundryClient"
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / APP_ID


def config_path() -> Path:
    return Path(os.environ.get("FOUNDRY_CLIENT_CONFIG") or (config_dir() / "client.toml"))


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


class ConfigError(ValueError):
    pass


def validate(cfg: dict) -> list[str]:
    """Problems that stop the stack from starting (empty list = fine)."""
    errs = []
    c = cfg["client"]
    if not str(c.get("backend_url", "")).startswith(("http://", "https://")):
        errs.append("client.backend_url must be an http(s) URL")
    if not isinstance(c.get("api_port"), int) or not 1024 <= c["api_port"] <= 65535:
        errs.append("client.api_port must be a port number (1024-65535)")
    for name, comp in cfg["components"].items():
        if name not in COMPONENTS:
            errs.append(f"unknown component {name!r}")
            continue
        if not isinstance(comp.get("enabled"), bool):
            errs.append(f"components.{name}.enabled must be true or false")
        for k in ("args", "secrets"):
            if k in comp and not (isinstance(comp[k], list) and all(isinstance(x, str) for x in comp[k])):
                errs.append(f"components.{name}.{k} must be a list of strings")
        named = comp.get("secrets") if isinstance(comp.get("secrets"), list) else []
        for k in [k for k in OWNER_KEYS if any(not KEYS.but([str(x)], k) for x in named)]:
            errs.append(f"components.{name}.secrets names {k}: that key is for a program "
                        "the owner starts (docs/OWNER.md), no component gets it")
        if "env" in comp and not (isinstance(comp["env"], dict)
                                  and all(isinstance(v, str) for v in comp["env"].values())):
            errs.append(f"components.{name}.env must map names to strings")
        if any(_secretish(k) for k in (comp.get("env") or {})):
            errs.append(f"components.{name}.env holds a secret-looking name; store it as a "
                        f"secret instead (it is kept in the OS keyring)")
    comps = cfg["components"]
    for name in SERVICE_COMPONENTS:
        comp = comps.get(name) or {}
        if comp.get("enabled") and not str(comp.get("path") or "").strip():
            errs.append(f"components.{name}.path is required to enable {name}")
        port = comp.get("port", 0)
        if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
            errs.append(f"components.{name}.port must be 0 or a port number")
    oc = comps.get("opencode") or {}
    oport = oc.get("port", OPENCODE.default_port)
    if isinstance(oport, bool) or not isinstance(oport, int) or not 1 <= oport <= 65535:
        errs.append("components.opencode.port must be a port number")
    elif comps["kilo"]["enabled"] and oc.get("enabled") and oport == comps["kilo"].get("port"):
        errs.append("components.opencode.port must differ from the Kilo server's port")
    if comps["kilo"]["enabled"] and not cfg["workspace"]["game"]:
        errs.append("workspace.game is required for the Kilo server (its working folder)")
    if comps["coordinator"]["enabled"] and not cfg["workspace"]["profiles"]:
        errs.append("workspace.profiles is required for the coordinator")
    wsp = cfg["workspace"].get("projects", {})
    if not isinstance(wsp, dict) or not all(
            isinstance(v, dict) and all(isinstance(x, str) for x in v.values())
            for v in wsp.values()):
        errs.append("workspace.projects must map project ids to {game, kilo_config} tables")
    for k in ("unhealthy_restart_seconds", "safe_restart_max_wait_minutes"):
        v = c.get(k)
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            errs.append(f"client.{k} must be a whole number, 0 or more")
    for k, lo in (("update_check_minutes", 5), ("update_gap_max_minutes", 5), ("keep_update_backups", 1)):
        v = c.get(k)
        if isinstance(v, bool) or not isinstance(v, int) or v < lo:
            errs.append(f"client.{k} must be a whole number, {lo} or more")
    for k in ("relay_enabled", "update_check", "auto_update", "clean_update_backups"):
        if not isinstance(c.get(k), bool):
            errs.append(f"client.{k} must be true or false")
    rh, rf = str(c.get("router_https") or ""), str(c.get("router_fingerprint") or "")
    from .release_source import host_ok
    if rh and not host_ok(rh.strip().rstrip("/")):
        errs.append("client.router_https must be https://<host>:<port>, or empty")
    if rf and not re.fullmatch(r"[0-9A-Fa-f]{2}(:?[0-9A-Fa-f]{2}){31}", rf.strip()):
        errs.append("client.router_fingerprint must be the certificate's SHA-256 (64 hex digits, "
                    "with or without colons), or empty")
    if bool(rh) != bool(rf):
        errs.append("client.router_https and client.router_fingerprint go together: set both, or "
                    "neither")
    if c.get("secret_store", "auto") not in ("auto", "keyring", "file"):
        errs.append("client.secret_store must be auto, keyring or file")
    lane = cfg.get("lane") if isinstance(cfg.get("lane"), dict) else {}
    if not isinstance(lane.get("enabled", False), bool):
        errs.append("lane.enabled must be true or false")
    if lane.get("listen", "127.0.0.1") not in LANE_LISTEN:
        errs.append("lane.listen must be one of " + ", ".join(LANE_LISTEN))
    if lane.get("enabled") and not str(lane.get("root") or "").strip():
        errs.append("lane.root is required when lane.enabled is on (the lane stores' folder)")
    for name in ("kilo", "opencode"):
        h = (comps.get(name) or {}).get("hostname", "127.0.0.1")
        if h not in LANE_LISTEN:
            errs.append(f"components.{name}.hostname must be one of " + ", ".join(LANE_LISTEN))
    if isinstance(cfg.get("resources"), dict):
        from .resources import validate as resources_validate
        errs += resources_validate(cfg["resources"])
    if isinstance(cfg.get("studio"), dict):
        from .studio import DEFAULTS as STUDIO_DEFAULTS, validate as studio_validate
        errs += studio_validate({**STUDIO_DEFAULTS, **cfg["studio"]})
    if isinstance(cfg.get("router_down"), dict):
        from .router_watch import validate as router_down_validate
        errs += router_down_validate({**DEFAULTS["router_down"], **cfg["router_down"]})
    if isinstance(cfg.get("claude_sessions"), dict):
        from .claude_sessions import validate as claude_sessions_validate
        errs += claude_sessions_validate({**DEFAULTS["claude_sessions"], **cfg["claude_sessions"]})
    return errs


# git's own config-by-environment names (GIT_CONFIG_COUNT / _KEY_n / _VALUE_n) hold
# config keys such as core.abbrev, never a secret
_NOT_SECRET = re.compile(r"^GIT_CONFIG_(COUNT|KEY_\d+|VALUE_\d+)$")


def _secretish(name: str) -> bool:
    n = name.upper()
    if _NOT_SECRET.match(n):
        return False
    return any(w in n for w in ("PASSWORD", "SECRET", "TOKEN", "_KEY", "APIKEY"))


def migrate(raw: dict) -> bool:
    """Bring an older settings document up to date in place. True when it changed."""
    comps = raw.get("components")
    changed = False
    if isinstance(comps, dict):
        for name in RETIRED_COMPONENTS:
            changed = comps.pop(name, None) is not None or changed
    cl = raw.get("client")
    if isinstance(cl, dict) and "relay" in cl:
        changed = _migrate_relay(cl) or changed
    return changed


def _migrate_relay(cl: dict) -> bool:
    """v0.181.295: the old settings page wrote `client.relay`, a key the relay never read;
    the switch the relay obeys is `client.relay_enabled` (relay.start_if_enabled). The old
    key is read this once and taken away, so a file keeps the meaning it had: what the
    relay did with it. That was nothing. The relay ran unless relay_enabled = false, and
    from v0.134.0 the page drew the box from the missing `relay` default, so every save
    wrote relay = false whatever was meant; turning that into relay_enabled = false would
    switch the relay off on every machine whose settings were ever saved. relay_enabled,
    when the file has it, stays as it is; without it the default (on) applies, as before."""
    cl.pop("relay")
    return True


# settings whose value is a table the user keys (env names, project ids): a save that names
# one replaces it whole, so a name taken out on the page is really gone (a plain merge
# would keep every old name)
_REPLACED_TABLES = ("workspace.projects", "components.*.env")


def merge_settings(cur: dict, incoming: dict) -> dict:
    """PUT /api/settings: `incoming` merged onto the current settings (_merge), except the
    user-keyed tables in _REPLACED_TABLES, which the incoming copy replaces."""
    out = _merge(cur, incoming)
    ws = incoming.get("workspace") if isinstance(incoming.get("workspace"), dict) else {}
    if "projects" in ws:
        out["workspace"]["projects"] = copy.deepcopy(ws["projects"])
    comps = incoming.get("components") if isinstance(incoming.get("components"), dict) else {}
    for name, comp in comps.items():
        if isinstance(comp, dict) and "env" in comp and isinstance(out["components"].get(name), dict):
            out["components"][name]["env"] = copy.deepcopy(comp["env"])
    return out


_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_KIND = {bool: "true or false", int: "a whole number", float: "a number", str: "text",
         list: "a list", dict: "a table (a JSON object)"}


def _flat(d: dict, prefix: str = "") -> dict[str, Any]:
    """Dotted leaves of a settings table; a dict whose default is a user-keyed table
    (env, projects, an empty {}) is one leaf."""
    out: dict[str, Any] = {}
    for k, v in d.items():
        p = f"{prefix}{k}"
        if isinstance(v, dict) and v and p not in ("workspace.projects",) and not p.endswith(".env"):
            out.update(_flat(v, p + "."))
        else:
            out[p] = v
    return out


DEFAULT_LEAVES: dict[str, Any] = _flat(DEFAULTS)


def check_input(incoming: dict) -> list[str]:
    """Types and ranges of what a save sends (PUT /api/settings), one message per bad value,
    checked against DEFAULTS. validate() then checks the merged result. Kept apart from
    validate() so a file that loads today still loads: only a new value is held to this."""
    errs: list[str] = []
    for path, v in _flat(incoming).items():
        if path not in DEFAULT_LEAVES:
            continue                                  # unknown keys: validate() decides
        d = DEFAULT_LEAVES[path]
        want = type(d)
        numeric = path.startswith("resources.") and want is int
        if want is bool:
            ok = isinstance(v, bool)
        elif numeric:
            ok = isinstance(v, (int, float)) and not isinstance(v, bool)
        elif want is int:
            ok = isinstance(v, int) and not isinstance(v, bool)
        else:
            ok = isinstance(v, want)
        if not ok:
            errs.append(f"{path} must be {_KIND[float if numeric else want]}"
                        + (f" (got {v!r})" if not isinstance(v, (dict, list)) else ""))
            continue
        if path.endswith(".port") and path.split(".")[1] in ("kilo", "rojo") and not 1 <= v <= 65535:
            errs.append(f"{path} must be a port number (1-65535)")
        elif path == "components.coordinator.poll_seconds" and v < 1:
            errs.append(f"{path} must be a whole number, 1 or more")
        elif path == "client.router_key" and not _ENV_NAME.match(v):
            errs.append(f"{path} must be a keyring entry name (letters, digits and _, "
                        f"e.g. FOUNDRY_CLIENT_KEY)")
        elif path == "client.state_dir" and not v.strip():
            errs.append(f"{path} must not be empty")
    return errs


def load(path: Path | None = None) -> dict:
    p = Path(path or config_path())
    raw: dict = {}
    if p.is_file():
        with open(p, "rb") as f:
            raw = tomllib.load(f)
        if migrate(raw):                       # drop retired tables quietly, keep one copy
            try:
                shutil.copy2(p, p.with_name(p.name + ".before-migration"))
                _write_toml(p, raw)            # v0.181.354 (C354-5): a temp name of its own
            except OSError:
                pass                           # read-only file: the in-memory copy is clean anyway
    cfg = _merge(DEFAULTS, raw)
    _keep_legacy_opencode_port(raw, cfg)
    return cfg


def peek(path: Path | None = None) -> dict:
    """The settings as load() returns them, without ever writing the file (a migration is
    applied to the copy in memory only). For readers that are not the client itself, e.g.
    the workstation installer asking for this machine's OpenCode port."""
    p = Path(path or config_path())
    raw: dict = {}
    if p.is_file():
        with open(p, "rb") as f:
            raw = tomllib.load(f)
        migrate(raw)
    cfg = _merge(DEFAULTS, raw)
    _keep_legacy_opencode_port(raw, cfg)
    return cfg


def _keep_legacy_opencode_port(raw: dict, cfg: dict) -> bool:
    """v0.181.303: OpenCode's default port moved from 4097 to 4120. A settings file whose
    [components.opencode] table exists but names no port was made for the old default, so
    it keeps 4097 (OPENCODE_LEGACY_PORT): its OpenCode server, and the projects that connect
    to it, stay where they were. Only the loaded copy changes (the next save writes the port
    out); an explicit port is never touched, and a file with no OpenCode table (or no file:
    a new install) takes the new default. True when the legacy port was applied."""
    comps = raw.get("components") if isinstance(raw.get("components"), dict) else {}
    oc = comps.get("opencode")
    if isinstance(oc, dict) and "port" not in oc:
        cfg["components"]["opencode"]["port"] = OPENCODE_LEGACY_PORT
        return True
    return False


def _write_toml(p: Path, data: dict) -> None:
    """v0.181.354 (D62, C354-5): write client.toml through a temporary file of its own (a
    unique name in the same folder), then rename it into place. Two saves at once (the
    running client's and account-setup's `workstation settings`, or two threads) each write
    their own file, so neither renames a file the other is still writing. The temporary file
    is removed when anything fails. On Windows a rename onto a file another save is renaming,
    or a reader holds open, fails for a moment: it is tried again for up to about 2 s."""
    fd, tmp = tempfile.mkstemp(prefix=f".{p.name}.", suffix=".tmp", dir=str(p.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            tomli_w.dump(data, f)
        if not _plat.is_windows():
            # mkstemp makes the file 0600; keep the mode client.toml had (0644 for a new one)
            try:
                mode = p.stat().st_mode & 0o777
            except OSError:
                mode = 0o644
            os.chmod(tmp, mode)
        for i in range(40):
            try:
                os.replace(tmp, p)
                break
            except PermissionError:
                if i == 39:
                    raise
                time.sleep(0.05)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def save(cfg: dict, path: Path | None = None) -> Path:
    errs = validate(cfg)
    if errs:
        raise ConfigError("; ".join(errs))
    p = Path(path or config_path())
    p.parent.mkdir(parents=True, exist_ok=True)
    _write_toml(p, cfg)
    return p


def expand(path: str) -> str:
    return os.path.expandvars(os.path.expanduser(path)) if path else ""
