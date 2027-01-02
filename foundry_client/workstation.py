"""A new main workstation from one enrollment (docs/plans/LINUX_WORKSTATION_PLAN.md W3), and
moving the work between workstations (W4: export / import).

install/workstation.sh (install/workstation.ps1 on Windows) trades the one-time code from
Access → Machines for the enrollment answer (the client keys, the game's clone settings, the
router's Kilo provider block, the project's coding client, an optional Studio slot code) and
hands it to `foundry_client workstation apply`, which:
  * stores the keys in the client's secret store (never printed);
  * writes client.toml (paths under the workstation root), the coordinator's project.toml,
    kilo.jsonc (and opencode.jsonc for an OpenCode project) and the media adapter's config;
  * writes the game's repo key for the clone (an ssh deploy key, or an https token).

Run again it is idempotent: what is set is kept (client.toml values you changed, the Kilo and
OpenCode server passwords, project.toml, kilo.jsonc). Without a code the installer repairs or
upgrades with the enrolment it has: `workstation fetch` reads the answer again with this
machine's own coordinator key (no new keys). A second project's code ADDS that project: its
game and kilo.jsonc go into [workspace.projects.<id>] beside the first, which stays the default
(workspace.game / workspace.project), and the keys are kept (the router extends them to it).

Layout under the root (default /srv/foundry; C:/Foundry on Windows):
    app/        the Foundry release (the deploy checkout; profiles in app/foundry_coordinator/projects)
    venv/       Python for the client and coordinator (bin/python; Scripts/python.exe on Windows)
    game/<id>/  the game checkout (one per project)
    state/      the coordinator's state (client.state_dir)
    config/     foundry-media.json (the default project) and foundry-media-<id>.json
"""
from __future__ import annotations

import json
import os
import re
import secrets as _random
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from typing import Optional

import tomli_w

import foundry_platform as _plat

DEFAULT_ROOT = "/srv/foundry"
# the generic profile a project without its own project.example.toml starts from
TEMPLATE = "_template"
# a Roblox kit game (its checkout has the kit's game.toml) starts from this one (v0.181.305)
KIT_EXAMPLE = "roblox"
ENROLLED_KEY = "FOUNDRY_COORDINATOR_KEY"        # machines.py WS_KEYS: <name> (orchestration)
PASSWORDS = ("KILO_SERVER_PASSWORD", "OPENCODE_SERVER_PASSWORD")
# the components that hold keys in their environment (restarted after a re-enrolment)
KEY_COMPONENTS = ("coordinator", "supervisor", "kilo", "opencode")


def is_windows_root(root: str) -> bool:
    return bool(re.match(r"^[A-Za-z]:([/\\]|$)", str(root or "")))


def layout(root: str, project: str, windows: Optional[bool] = None) -> dict:
    """The workstation's paths. Windows (a root like C:/Foundry, or windows=True): the venv's
    python is Scripts/python.exe, which is what kilo.jsonc's foundry-media command runs."""
    r = root.replace("\\", "/").rstrip("/") or DEFAULT_ROOT
    win = is_windows_root(r) if windows is None else bool(windows)
    j = lambda *p: "/".join([r, *p])                            # noqa: E731 (forward slashes)
    return {"root": r, "app": j("app"), "venv": j("venv"), "game": j("game", project),
            "state": j("state"), "config": j("config"),
            "media_config": j("config", f"foundry-media-{project}.json"),
            "profiles": j("app", "foundry_coordinator", "projects"),
            "python": j("venv", "Scripts", "python.exe") if win else j("venv", "bin", "python")}


def coding_clients(enr: dict) -> list[str]:
    """The coding clients the project uses (the router's answer; kilo when it does not say)."""
    kinds = {str(k) for k in (enr.get("coding_clients") or []) if k in ("kilo", "opencode")}
    if enr.get("client_kind") in ("kilo", "opencode"):
        kinds.add(enr["client_kind"])
    return sorted(kinds) or ["kilo"]


def uses_opencode(enr: dict) -> bool:
    return "opencode" in coding_clients(enr)


# ----------------------------------------------------------------------------- pure builders

def project_entry(L: dict) -> dict:
    return {"game": L["game"], "kilo_config": L["game"] + "/kilo.jsonc"}


def client_settings(enr: dict, L: dict, secret_store: str = "auto",
                    ports: Optional[dict] = None) -> dict:
    """The client.toml values a new workstation gets (merged onto the defaults). `ports`: what
    a fresh install picked (v0.181.314, ports.py); only a port that moved off its usual one is
    written, so a machine with free ports gets the file it always got."""
    project = enr["project"]
    coord = ["KILO_SERVER_PASSWORD", "FOUNDRY_COORDINATOR_KEY"]
    comps = {
        # Kilo passes FOUNDRY_KEY on to the media adapter it starts (stdio MCP)
        "kilo": {"secrets": ["KILO_SERVER_PASSWORD", "FOUNDRY_KEY_KILO", "FOUNDRY_KEY"]},
        "coordinator": {"secrets": coord},
    }
    if uses_opencode(enr):
        # the project's coding client is OpenCode ([client] kind = "opencode"): its server
        # runs beside Kilo and the coordinator holds its password
        comps["opencode"] = {"enabled": True,
                             "secrets": ["OPENCODE_SERVER_PASSWORD", "FOUNDRY_KEY_OPENCODE"]}
        coord.append("OPENCODE_SERVER_PASSWORD")
    from .ports import DEFAULTS as USUAL
    moved = {k: v for k, v in (ports or {}).items() if v and v != USUAL.get(k)}
    for name in ("kilo", "opencode"):
        if name in moved:
            comps.setdefault(name, {})["port"] = moved[name]
    client = {"backend_url": enr.get("router_http") or enr.get("router") or "",
              "state_dir": L["state"], "secret_store": secret_store,
              "router_key": "FOUNDRY_CLIENT_KEY"}
    if "client" in moved:
        client["api_port"] = moved["client"]
    client.update(https_router(enr))
    return {
        "client": client,
        "workspace": {"game": L["game"], "profiles": L["profiles"], "deploy": L["app"],
                      "kilo_config": L["game"] + "/kilo.jsonc", "project": project,
                      "projects": {project: project_entry(L)}},
        "components": comps,
    }


# v0.181.379, what an enrolment or repair answer may change about the router's certificate. A pin
# comes from this side only: the fingerprint someone gave or confirmed, or the stored one
# (`tls_pinned`); `tls_trusted` says that the normal check passed (chain, name, dates). Whoever
# reads an answer writes both over whatever the router sent. An answer read without a pin, through
# a reverse proxy or over http, never sets, changes or drops a stored pin; only a new enrolment
# with another router does (follow_router). An address checked the normal way stays https.

def keep_address(enr: dict) -> dict:
    """An answer read at a trusted https address: that address is the one to keep, whatever the
    router names (it would name plain http when it does not know the proxy)."""
    at, said = str(enr.get("router") or "").rstrip("/"), str(enr.get("router_http") or "")
    if enr.get("tls_trusted") is not True or not at.startswith("https://") or said == at:
        return enr
    kilo = json.dumps(enr.get("kilo_provider") or {})
    if said:
        kilo = kilo.replace(json.dumps(said.rstrip("/"))[1:-1], json.dumps(at)[1:-1])
    return {**enr, "router_http": at, "kilo_provider": json.loads(kilo)}


def https_router(enr: dict) -> dict:
    """v0.181.363 (R5b): the router's https address and its certificate's SHA-256, when this answer
    was read over https with that certificate pinned (`tls_pinned`, written by the installers):
    where the client reads the release sources (release_source.py). Else {}: with a trusted
    certificate it reads them at the router's address itself."""
    from .release_source import host_ok
    url = str(enr.get("router") or "").rstrip("/")
    pin = str(enr.get("tls_pinned") or "").replace(":", "").strip().lower()
    if not host_ok(url) or not re.fullmatch(r"[0-9a-f]{64}", pin):
        return {}
    return {"router_https": url, "router_fingerprint": pin}


def _hex(fp) -> str:
    return str(fp or "").replace(":", "").strip().lower()


def follow_router(cfg: dict, enr: dict) -> None:
    """The two values in step with the router that answered now (as Setup does): the pinned https
    address it was read at; none when this machine was enrolled (all keys new) without a pin with
    another router than the one they name. A repair or another project leaves them: the same router
    often has two names (its http address is an IP, its https one a host name, or the proxy's). So
    does an answer that names the pinned certificate as its own: the same router, another way."""
    import urllib.parse
    got, cl = https_router(enr), cfg["client"]
    host = urllib.parse.urlsplit(str(enr.get("router") or "")).hostname
    was = urllib.parse.urlsplit(str(cl.get("router_https") or "")).hostname
    if got:
        cl.update(got)
    elif enr.get("keys") and not enr.get("keys_kept") and was and host and was != host \
            and _hex((enr.get("tls") or {}).get("fingerprint")) != _hex(cl.get("router_fingerprint")):
        cl.update(router_https="", router_fingerprint="")


def wanted_ports(enr: dict) -> dict:
    """The ports a fresh install picks (v0.181.314): the client, Kilo, and OpenCode for an
    OpenCode project. Rojo keeps its port (the game's default.project.json names it)."""
    from .ports import DEFAULTS as USUAL
    out = {"client": USUAL["client"], "kilo": USUAL["kilo"]}
    if uses_opencode(enr):
        out["opencode"] = USUAL["opencode"]
    return out


def _fill(cur: dict, want: dict, defaults: dict) -> dict:
    """`want` onto `cur` without undoing an edit: a value is set where `cur` has none, the
    default or an empty one; lists gain the entries they lack (order kept); a value someone
    changed stays."""
    out = dict(cur)
    for k, v in want.items():
        d = defaults.get(k) if isinstance(defaults, dict) else None
        c = out.get(k)
        if isinstance(v, dict):
            out[k] = _fill(c if isinstance(c, dict) else {}, v, d if isinstance(d, dict) else {})
        elif isinstance(v, list) and isinstance(c, list):
            out[k] = c + [x for x in v if x not in c]
        elif c is None or c == "" or c == d or c == []:
            out[k] = v
    return out


def merged_settings(cfg: dict, want: dict, fresh: bool) -> dict:
    """client.toml after an install run. A fresh file takes every installer value; a re-run
    keeps what is there (_fill). Another project than the configured one is ADDED under
    workspace.projects; the first stays the default (workspace.game / workspace.project)."""
    from . import config
    ws_old = dict(cfg.get("workspace") or {})
    ws_new = want["workspace"]
    first = str(ws_old.get("project") or "")
    projects = {k: dict(v) for k, v in (ws_old.get("projects") or {}).items()
                if isinstance(v, dict)}
    if first and ws_old.get("game") and first not in projects:
        projects[first] = {"game": ws_old["game"],
                           "kilo_config": ws_old.get("kilo_config") or ws_old["game"] + "/kilo.jsonc"}
    for k, v in ws_new["projects"].items():
        projects[k] = {**v, **projects.get(k, {})} if not fresh else v
    if first and first != ws_new["project"]:
        want = {**want, "workspace": {"projects": projects}}
    else:
        want = {**want, "workspace": {**ws_new, "projects": projects}}
    if fresh:
        return config._merge(cfg, want)                               # noqa: SLF001
    out = _fill(cfg, want, config.DEFAULTS)
    out["workspace"]["projects"] = projects
    return out


def project_toml(example_text: str, enr: dict, L: dict, opencode_port: int = 0,
                 kit: Optional[dict] = None, kilo_port: int = 0) -> str:
    """The coordinator's local project.toml from the release's project.example.toml (or the
    generic template's) with this workstation's paths and addresses (comments are not kept;
    every value is). An OpenCode project's url names `opencode_port`, this workstation's
    OpenCode server port (0 = OpenCode's default, 4120 since v0.181.303)."""
    raw = tomllib.loads(example_text)
    project = enr["project"]
    if raw.get("id") != project:           # the generic template: this project's own id
        raw["id"] = project
        raw["name"] = project
    raw.setdefault("workspace", {})["path"] = L["game"]
    if kit:                                # a Roblox kit game: [roblox] from its game.toml
        kit_values(raw, kit)
        router_switches(raw)
    game = enr.get("game") or {}
    if game.get("branch"):
        raw["workspace"]["branch"] = game["branch"]
    if game.get("remote"):
        raw["workspace"]["remote"] = game["remote"]
    cl = raw.setdefault("client", {})
    kind = enr.get("client_kind") if enr.get("client_kind") in ("kilo", "opencode") \
        else cl.get("kind", "kilo")
    cl["kind"] = kind
    if kind == "opencode":
        from foundry_automation.agent_backends import OPENCODE
        cl["url"] = f"http://127.0.0.1:{int(opencode_port or 0) or OPENCODE.default_port}"
        cl["password_env"] = "OPENCODE_SERVER_PASSWORD"
    else:
        cl["url"] = f"http://127.0.0.1:{int(kilo_port or 0) or 4096}"
    rojo_probes(raw, enr)
    ext = cl.setdefault("permissions", {}).setdefault("external_directory", {})
    for k in [k for k in ext if re.match(r"^[A-Za-z]:[/\\]", k)]:       # Windows source roots
        ext.pop(k)
    ext[L["root"]] = "allow"
    ext[L["root"] + "/*"] = "allow"
    if enr.get("router_http"):
        raw.setdefault("foundry", {})["url"] = enr["router_http"]
    return ("# written by `foundry_client workstation apply` (install/workstation.sh); the router's\n"
            "# settings (Automation → Settings) overlay it, so change values there\n"
            + tomli_w.dumps(raw))


def rojo_probes(raw: dict, enr: dict) -> dict:
    """v0.181.314: a game whose Studio sync is not Rojo gets no Rojo preflight probe (a stopped
    Rojo would hold every session). The mode as the coordinator reads it (studio_sync.mode_of):
    the profile's own [roblox] / [animaluprising] value, else the router's answer, else Rojo."""
    from foundry_automation.studio_sync import KEY, LEGACY_TABLE, TABLE, mode_of
    tables = [raw.get(t) for t in (TABLE, LEGACY_TABLE) if isinstance(raw.get(t), dict)]
    if any(KEY in t for t in tables):
        sync = mode_of(raw)
    elif enr.get("studio_sync"):
        sync = mode_of(str(enr["studio_sync"]))
    else:
        return raw
    auto = raw.get("automation") if isinstance(raw.get("automation"), dict) else None
    eps = list((auto or {}).get("preflight_endpoints") or [])
    if auto is not None and eps and sync != "rojo":
        auto["preflight_endpoints"] = [
            e for e in eps
            if not (str(e).split("=", 1)[0].strip().lower() == "rojo" or ":34872" in str(e))]
    return raw


def media_config(enr: dict, L: dict) -> dict:
    out = L["game"] + "/assets/generated/_unapproved"
    return {"foundry_url": enr.get("router_http") or "", "roots": [out], "default_dir": out,
            "wait_seconds": 50, "sidecar": True, "allow_read_outside": False}


def kilo_jsonc(enr: dict, L: dict) -> str:
    """A first kilo.jsonc: the router's provider block, the implementer as the model, and the
    media adapter (its config is this project's own file). The coordinator adds the role
    permission blocks (apply-kilo-config) and, with studio.main_slot set, the Studio MCP
    servers on the slot."""
    block = dict(enr.get("kilo_provider") or {})
    model = f"foundry/{enr['implementer']}" if enr.get("implementer") else ""
    doc = {"$schema": "https://app.kilo.ai/config.json", **block}
    if model:
        doc.update({"model": model, "small_model": model})
    doc.update({"default_agent": "code", "snapshot": False, "permission": {},
                "mcp": {"foundry-media": {
                    "type": "local", "enabled": True,
                    "command": [L["python"], L["app"] + "/contrib/media-adapter/foundry_media_mcp.py",
                                "--config", L.get("media_config")
                                or L["config"] + "/foundry-media.json"]}}})
    return json.dumps(doc, indent=2) + "\n"


# ----------------------------------------------------------------------------- applying

def _write_private(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def ssh_host(url: str) -> str:
    """The ssh host of a clone URL as known_hosts names it: host, or [host]:port for another
    port; "" for an https / file URL."""
    url = str(url or "").strip()
    m = re.match(r"^ssh://(?:[^@/]+@)?(\[[^\]]+\]|[^:/]+)(?::(\d+))?/", url)
    if m:
        host, port = m.group(1).strip("[]"), m.group(2)
        return f"[{host}]:{port}" if port and port != "22" else host
    m = re.match(r"^(?:[^@/:]+@)?([^:/]+):(?!//)", url)       # scp form: git@host:path
    if m and "://" not in url and len(m.group(1)) > 1:      # C:/x is a Windows path
        return m.group(1)
    return ""


KEY_TYPES = ("ssh-", "ecdsa-", "sk-")


def pin_lines(pin) -> list:
    """The pinned host key setting as lines (a list from the settings, or text)."""
    if isinstance(pin, (list, tuple)):
        return [str(x) for x in pin if str(x).strip()]
    return [x for x in str(pin or "").splitlines() if x.strip()]


def pin_entries(pin, hosts: list) -> list:
    """known_hosts lines from the pin: `host type key` kept, a bare `type key` given every
    host in `hosts`. Several keys run together on one line are split at each key type;
    comments and @-marker lines are skipped."""
    out = []
    for ln in pin_lines(pin):
        toks = ln.split()
        if not toks or toks[0].startswith(("#", "@")):
            continue
        pending, i = None, 0
        while i < len(toks):
            t = toks[i]
            if t.startswith(KEY_TYPES) and i + 1 < len(toks):
                for h in ([pending] if pending else hosts):
                    if h:
                        out.append(f"{h} {t} {toks[i + 1]}")
                pending, i = None, i + 2
            else:
                pending, i = t, i + 1
    return list(dict.fromkeys(out))


def known_hosts(enr: dict, home: str) -> str:
    """[workspace] ssh_host_key, pinned (v0.181.305): written to
    ~/.ssh/foundry-<id>-known_hosts. A bare `type key` line is for clone_url's and push_url's
    ssh hosts. "" when no key is set or no line names a host."""
    game = enr.get("game") or {}
    hosts = [h for h in dict.fromkeys((ssh_host(game.get("clone_url") or ""),
                                       ssh_host(game.get("push_url") or ""))) if h]
    lines = pin_entries(game.get("ssh_host_key"), hosts)
    if not lines:
        return ""
    path = os.path.join(home, ".ssh", f"foundry-{enr['project']}-known_hosts")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")
    return path


def git_commands(access: dict, known: str, push_url: str) -> dict:
    """What the installers run for the clone and set in the checkout (v0.181.305):
    clone_ssh (GIT_SSH_COMMAND for the clone), core_ssh (core.sshCommand afterwards) and
    push_url (remote.origin.pushurl). With no pinned host key and no push URL these are the
    commands the installers always ran."""
    # OpenSSH reads UserKnownHostsFile as a space-separated list, and the shell git runs the
    # command with drops quotes: a path with a space goes as ~/.ssh/<file> (ssh expands ~)
    kh = known
    if known and " " in known:
        kh = "~/.ssh/" + os.path.basename(known)
    trust = (f'-o UserKnownHostsFile="{kh}" -o StrictHostKeyChecking=yes' if known
             else "-o StrictHostKeyChecking=accept-new")
    if access.get("kind") == "ssh" and access.get("path"):
        base = f'ssh -i "{access["path"]}" -o IdentitiesOnly=yes'
        clone, core = f"{base} {trust}", (f"{base} {trust}" if known else base)
    elif known:
        clone = core = f"ssh {trust}"
    else:
        clone = core = ""
    return {"clone_ssh": clone, "core_ssh": core, "push_url": str(push_url or "").strip(),
            "known_hosts": known}


def repo_access(enr: dict, home: str) -> dict:
    """Write the game's repo key where git finds it: {kind: none|ssh|https, path, git_env}.
    An ssh private key -> ~/.ssh/foundry-<id>-repo (GIT_SSH_COMMAND); anything else is an https
    token -> ~/.git-credentials for the clone URL's host (credential.helper store). No key in
    the answer (a repair run) and an ssh key written before: that one is used. v0.181.305: also
    the clone and checkout commands (git_commands) with the pinned host key and push URL."""
    out = _repo_key(enr, home)
    game = enr.get("game") or {}
    return {**out, **git_commands(out, known_hosts(enr, home), game.get("push_url") or "")}


def _repo_key(enr: dict, home: str) -> dict:
    game = enr.get("game") or {}
    key = game.get("repo_key")
    ssh_path = os.path.join(home, ".ssh", f"foundry-{enr['project']}-repo")
    ssh = {"kind": "ssh", "path": ssh_path,
           "ssh_command": f"ssh -i {ssh_path} -o IdentitiesOnly=yes "
                          "-o StrictHostKeyChecking=accept-new"}
    if not key:
        if os.path.isfile(ssh_path):
            return ssh
        return {"kind": "none", "path": "", "problem": game.get("repo_key_problem") or ""}
    if "PRIVATE KEY-----" in key:
        _write_private(ssh_path, key.strip() + "\n")
        return ssh
    url = game.get("clone_url") or ""
    host = re.sub(r"^https?://([^/@]*@)?", "", url).split("/")[0]
    if not host:
        return {"kind": "none", "path": "", "problem": "a token needs an https clone URL"}
    path = os.path.join(home, ".git-credentials")
    lines = []
    try:
        with open(path, encoding="utf-8") as f:
            lines = [ln for ln in f.read().splitlines() if ln and not ln.endswith("@" + host)]
    except OSError:
        pass
    lines.append(f"https://x-access-token:{key.strip()}@{host}")
    _write_private(path, "\n".join(lines) + "\n")
    return {"kind": "https", "path": path}


class NotEnrolled(ValueError):
    pass


class OtherUser(ValueError):
    """One user per machine (D28, v0.181.323)."""


OWNER_FILE = "machine-owner"            # beside client.toml: whose client this machine runs


def recorded_owner(cfg_path: Path) -> str:
    try:
        return (Path(cfg_path).parent / OWNER_FILE).read_text(encoding="utf-8").strip()[:40]
    except OSError:
        return ""


def check_owner(enr: dict, cfg_path: Path, fresh: bool) -> str:
    """The enrollment's owner (the router names it from v0.181.323; "" from an older router).
    D28, one user per machine: a user's workstation (owner_admin false) is refused on a machine
    that already runs a client for someone else, or a client set up before owners were recorded
    (an admin's). An admin's enrollment or repair is never refused: an admin may take a PC over.
    The router refuses the same before the code is spent; this is the second check."""
    owner = str(enr.get("owner") or "").strip()[:40]
    had = recorded_owner(cfg_path)
    user = bool(owner) and enr.get("owner_admin") is False
    if user and not fresh and had != owner:
        who = had or "an admin"
        raise OtherUser(f"this machine already runs a Foundry client for {who}: one user per "
                        f"machine. Install {owner}'s workstation on another PC, or remove "
                        f"that client from this one first (uninstall it, then delete "
                        f"{Path(cfg_path).parent})")
    return owner or had


def enrolled_before(cfg_path: Path) -> bool:
    """Does this PC already hold a workstation enrolment (not merely the client.toml the
    client writes on its first run, before the setup wizard)? A read that fails counts as
    one when client.toml exists (D28 stays on the safe side)."""
    p = Path(cfg_path)
    if not p.is_file():
        return False
    try:
        return bool(enrolled(p).get("enrolled"))
    except Exception:                                            # noqa: BLE001
        return True


def enroll_fields(cfg_path: Optional[Path] = None) -> dict:
    """What an enrollment request says about this PC (D28): whose client it already runs."""
    from . import config
    p = Path(cfg_path or config.config_path())
    return {"machine_owner": recorded_owner(p), "has_client": enrolled_before(p)}


def apply(enr: dict, root: str = DEFAULT_ROOT, secret_store: str = "auto",
          home: Optional[str] = None, cfg_path: Optional[Path] = None) -> dict:
    """Everything a workstation needs from its enrollment (or repair) answer. Returns a
    summary with no secret values (what install/workstation.sh prints); `keys_changed` says
    whether new keys were stored, so the installer restarts a running client."""
    from . import config, secrets
    if enr.get("kind") != "workstation":
        raise ValueError("this enrollment is not for a workstation (made on Access → Machines → "
                         "Add a workstation)")
    L = layout(root, enr["project"])
    home = home or os.path.expanduser("~")
    p = Path(cfg_path or config.config_path())
    fresh = not p.is_file()
    # D28, before anything is written; a client.toml with no enrolment (the client writes one
    # on its first run, before the setup wizard) is a fresh machine here
    owner = check_owner(enr, p, not enrolled_before(p))
    cfg = config.load(cfg_path)
    if not fresh and secret_store == "auto":     # a re-run keeps the store it has
        secret_store = str(cfg["client"].get("secret_store") or "auto")
    secrets.configure({"client": {**cfg["client"], "secret_store": secret_store}})
    keys = dict(enr.get("keys") or {})
    if not keys and not secrets.get(ENROLLED_KEY):
        raise NotEnrolled("this answer has no keys and this machine has none: a code that adds a "
                          "project works on the workstation already enrolled; here, use a code "
                          "from Add a workstation (or New code to re-enrol)")
    stored = []
    for name, value in sorted(keys.items()):
        secrets.set_secret(name, value)
        stored.append(name)
    for pw in PASSWORDS:                # kept on every re-run: Kilo / OpenCode keep working
        if pw == "OPENCODE_SERVER_PASSWORD" and not uses_opencode(enr):
            continue
        if not secrets.get(pw):
            secrets.set_secret(pw, _random.token_urlsafe(24))
            stored.append(f"{pw} (new, random)")
    picked: dict = {}
    if fresh:                           # v0.181.314: a port someone else holds is not taken
        from . import ports as _ports
        picked = _ports.pick_all(wanted_ports(enr), _ports.busy_for_us)
    want = client_settings(enr, L, secret_store, picked)
    merged = merged_settings(cfg, want, fresh)
    follow_router(merged, enr)
    saved = config.save(merged, cfg_path)
    if owner:
        (Path(saved).parent / OWNER_FILE).write_text(owner + "\n", encoding="utf-8")
    access = repo_access(enr, home)
    os.makedirs(L["config"], exist_ok=True)
    default = merged["workspace"].get("project") or enr["project"]
    media = [L["media_config"]] + ([L["config"] + "/foundry-media.json"]
                                   if default == enr["project"] else [])
    for path in media:                  # foundry-media.json: what older kilo.jsonc files name
        with open(path, "w", encoding="utf-8") as f:
            json.dump(media_config(enr, L), f, indent=2)
    return {"router_https": merged["client"].get("router_https") or "",
            "client_toml": str(saved), "secret_store": secrets.store_in_use(),
            "secrets_stored": stored, "keys_changed": bool(keys),
            "keys_kept": list(enr.get("keys_kept") or []), "layout": L,
            "project": enr["project"], "default_project": default,
            "projects": sorted((merged["workspace"].get("projects") or {}).keys()),
            "coding_clients": coding_clients(enr),
            "ports_moved": {k: v for k, v in picked.items() if v != wanted_ports(enr).get(k)},
            "repo": {k: v for k, v in access.items()},
            "studio_slot": (enr.get("studio") or {}).get("slot") or "", "owner": owner}


def kit_game(game_dir: str) -> dict:
    """The game checkout's game.toml when it is a Roblox kit game ([game] kit_version set),
    else {} (v0.181.305)."""
    try:
        with open(os.path.join(game_dir, "game.toml"), "rb") as f:
            d = tomllib.load(f)
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) and (d.get("game") or {}).get("kit_version") else {}


def example_for(profiles: str, project: str, game_dir: str = "") -> str:
    """The project's own project.example.toml; else, for a Roblox kit game (its checkout has
    the kit's game.toml), the kit's projects/roblox/project.example.toml; else the generic
    template's."""
    own = os.path.join(profiles, project, "project.example.toml")
    if os.path.isfile(own):
        return own
    kit = os.path.join(profiles, KIT_EXAMPLE, "project.example.toml")
    if game_dir and kit_game(game_dir) and os.path.isfile(kit):
        return kit
    return os.path.join(profiles, TEMPLATE, "project.example.toml")


def router_switches(raw: dict) -> dict:
    """v0.181.367: the kit's example switches on a NEW game's automation, through its first
    settings draft. This local copy sits under the router's settings, and a key the router
    never had is taken from here: a game deployed before those switches were in the example
    would get them by enrolling one more workstation. So they are left to the router."""
    for k in ("lifecycle", "telemetry", "automation", "lanes", "frontier_primary",
              "retry_guidance", "training", "skills"):
        raw.pop(k, None)
    for k, keep in (("fast_lane", ("gate_module",)), ("helpers", ("worker_client",)),
                    ("lead_manager", ("kilo_client",))):
        if isinstance(raw.get(k), dict):
            raw[k] = {x: v for x, v in raw[k].items() if x in keep}
    for k in ("researcher", "image_generator"):
        (raw.get("roles") or {}).pop(k, None)
    ap = raw.get("approval")
    if isinstance(ap, dict):
        for k in ("asset_judge", "visual_model"):
            ap.pop(k, None)
        ap["rules"] = [r for r in ap.get("rules") or [] if r.get("rubric") != "asset"]
    return raw


def kit_values(raw: dict, game: dict) -> dict:
    """[roblox] values of a kit game's profile from its game.toml (ids, prefix, sync, ports)."""
    g, ids, ports = game.get("game") or {}, game.get("ids") or {}, game.get("ports") or {}
    rb = raw.setdefault("roblox", {})
    if g.get("env_prefix"):
        rb["env_prefix"] = str(g["env_prefix"])
    if g.get("studio_sync") in ("rojo", "mcp_push", "manual"):
        rb["studio_sync"] = g["studio_sync"]
    for src, dst in (("test_universe", "test_universe_id"), ("test_place", "test_place_id"),
                     ("live_universe", "live_universe_id")):
        if isinstance(ids.get(src), int):
            rb[dst] = ids[src]
    if isinstance(ids.get("live_place"), int) and ids["live_place"]:
        rb["never_publish_place_ids"] = [ids["live_place"]]
    for src, dst in (("rojo", "rojo_port"), ("push_bridge", "push_bridge_port")):
        if isinstance(ports.get(src), int) and ports[src]:
            rb[dst] = ports[src]
    if g.get("name") and raw.get("name") == raw.get("id"):
        raw["name"] = str(g["name"])
    return raw


def write_profile(enr: dict, root: str = DEFAULT_ROOT, cfg_path: str | None = None) -> dict:
    """project.toml, kilo.jsonc and (an OpenCode project) opencode.jsonc, once the release and
    the game are cloned. An existing file is kept: a re-run never overwrites your edits. A
    project without its own profile folder starts from projects/_template. A new OpenCode
    project's url names the OpenCode port of this machine's client.toml (`cfg_path`, default
    the client's own): 4120 on a new install, 4097 on one set up before v0.181.303."""
    L = layout(root, enr["project"])
    pdir = os.path.join(L["profiles"], enr["project"])
    out = {"project_toml": os.path.join(pdir, "project.toml"),
           "kilo_jsonc": L["game"] + "/kilo.jsonc", "written": [], "problems": []}
    if not os.path.isfile(out["project_toml"]):
        src = example_for(L["profiles"], enr["project"], L["game"])
        from_kit = (enr["project"] != KIT_EXAMPLE and os.path.normpath(src) == os.path.normpath(
            os.path.join(L["profiles"], KIT_EXAMPLE, "project.example.toml")))
        oport = kport = 0
        from . import config
        from .components import kilo_port, opencode_port
        try:
            comps = config.peek(cfg_path)["components"]
        except (OSError, ValueError):
            comps = {}
        if comps:
            if uses_opencode(enr):
                oport = opencode_port(comps)
            kport = kilo_port(comps)              # v0.181.314: the port this install picked
        with open(src, encoding="utf-8") as f:
            text = project_toml(f.read(), enr, L, oport,
                                kit_game(L["game"]) if from_kit else None, kport)
        os.makedirs(pdir, exist_ok=True)
        with open(out["project_toml"], "w", encoding="utf-8") as f:
            f.write(text)
        out["written"].append("project.toml" + (" (from the generic template)"
                                                if TEMPLATE in src else
                                                " (from the Roblox kit's example)"
                                                if from_kit else ""))
    if not os.path.isfile(out["kilo_jsonc"]):
        with open(out["kilo_jsonc"], "w", encoding="utf-8") as f:
            f.write(kilo_jsonc(enr, L))
        out["written"].append("kilo.jsonc")
    if uses_opencode(enr):
        oc = opencode_jsonc(out["project_toml"], out["kilo_jsonc"])
        out["problems"] += oc.pop("problems", [])
        out.update(oc)
        if oc.get("opencode_written"):
            out["written"].append("opencode.jsonc")
    return out


def opencode_jsonc(project_toml_path: str, kilo_jsonc_path: str) -> dict:
    """The coordinator's own `agent-config --apply` (agent_config.write): the first
    opencode.jsonc of an OpenCode project, its provider block from kilo.jsonc. Never
    overwrites; a problem is reported, not raised (the installer warns)."""
    try:
        from foundry_coordinator import profile as P
        from foundry_coordinator.agent_config import AgentConfigError, target_path, write
    except ImportError as e:                       # the coordinator is not importable here
        return {"opencode_written": False, "problems": [f"opencode.jsonc: {e}"]}
    try:
        prof = P.load(project_toml_path)
        if prof.client.get("kind") != "opencode":
            return {"opencode_written": False, "problems": []}
        if os.path.isfile(target_path(prof)):
            return {"opencode_jsonc": target_path(prof), "opencode_written": False,
                    "problems": []}
        left = write(prof, provider_from=kilo_jsonc_path, apply=True)["left_out"]
        return {"opencode_jsonc": target_path(prof), "opencode_written": True, "problems": [
            f"opencode.jsonc: not copied from {os.path.basename(kilo_jsonc_path)}, because they can hold a key: "
            f"{', '.join(left)}. If the router needs them, write them in yourself"] if left else []}
    except (AgentConfigError, P.ProfileError, OSError, ValueError) as e:
        return {"opencode_written": False, "problems": [f"opencode.jsonc: {e}"]}


def merge_settings(want: dict, cfg_path: Optional[Path] = None, force: tuple = (),
                   force_all: bool = False) -> dict:
    """client.toml with an installer's values: all of them on a new file; on an existing one
    only where nothing (or the default) is set, so an edit survives a re-run (install/slot.ps1;
    the same rule as apply). v0.181.347: `force` names dotted keys ("studio.mcp_relay_reader")
    the installer owns: those take `want`'s value on an existing file too (a key `want` lacks
    is left as it is). v0.181.353 (D62): `force_all`: every key of `want` takes its value on an
    existing file too (a list is replaced, not added to); keys `want` lacks are left as they
    are (account-setup.ps1 after a change of user: the new owner's settings, whatever the old
    owner's client.toml held)."""
    from . import config
    p = Path(cfg_path or config.config_path())
    fresh = not p.is_file()
    cfg = config.load(cfg_path)
    if fresh or force_all:
        merged = config._merge(cfg, want)  # noqa: SLF001
    else:
        merged = _fill(cfg, want, config.DEFAULTS)
    for key in force:
        parts = [x for x in str(key).split(".") if x]
        src = want
        for k in parts[:-1]:
            src = src.get(k) if isinstance(src, dict) else None
        if not parts or not isinstance(src, dict) or parts[-1] not in src:
            continue
        dst = merged
        for k in parts[:-1]:
            if not isinstance(dst.get(k), dict):
                dst[k] = {}
            dst = dst[k]
        dst[parts[-1]] = src[parts[-1]]
    return {"client_toml": str(config.save(merged, cfg_path)), "fresh": fresh}


# ----------------------------------------------------------------------------- repair / upgrade

def enrolled(cfg_path: Optional[Path] = None) -> dict:
    """{enrolled, project, projects, backend_url}: does this machine hold a workstation
    enrolment (its client.toml and its coordinator key)? Reads no value out."""
    from . import config, secrets
    p = Path(cfg_path or config.config_path())
    if not p.is_file():
        return {"enrolled": False, "project": "", "projects": [], "backend_url": ""}
    cfg = config.load(cfg_path)
    secrets.configure(cfg)
    ws = cfg.get("workspace") or {}
    return {"enrolled": bool(secrets.get(ENROLLED_KEY)), "project": ws.get("project") or "",
            "projects": sorted((ws.get("projects") or {}).keys())
            or ([ws["project"]] if ws.get("project") else []),
            "backend_url": cfg["client"].get("backend_url") or ""}


def pinned_router(cfg_path: Optional[Path] = None) -> dict:
    """{router_https, router_fingerprint} from client.toml when that address answers with that
    certificate now, else {}: a repair with no address given reads its answer there (v0.181.363)."""
    from . import config
    cl = config.load(cfg_path)["client"]
    got = https_router({"router": cl.get("router_https"), "tls_pinned": cl.get("router_fingerprint")})
    if not got:
        return {}
    try:
        _connect(got["router_https"], got["router_fingerprint"], timeout=5).close()
    except (OSError, RuntimeError, ValueError):
        return {}
    return got


class NotTrusted(OSError):
    """An https router whose certificate failed the normal check, and no fingerprint was given:
    nothing was sent. `reason`: why, in OpenSSL's words."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(f"the router's certificate is not trusted here ({reason}) and no "
                         "--fingerprint was given (Access → Secrets → Transport shows it)")


# an address that sends a machine elsewhere is not the router's own answer (nothing follows it)
REDIRECT = ("the address answered with a redirect. Does your reverse proxy ask for its own sign-in? It "
            "must leave out the paths that machines use (docs/INSTALL_ROUTER.md, section 6)")
# names a home router gives out: plain http and https are both usual there
HOME_NAMES = (".lan", ".local", ".home", ".internal", ".localdomain", ".localhost", ".home.arpa")


def with_scheme(address: str) -> str:
    """A router address with its scheme, as the installers read it (with_scheme / Add-Scheme): ports
    443 and 11436, and a DNS name alone, are https, so a code never goes to a public name in clear;
    an IP address, a single name, a home-only name (router.lan) with a port and the router's plain
    port 11435 stay http. ValueError: a home-only name alone, or a public name with another port,
    can be either."""
    if "://" in address:
        return address
    h = address.split("/")[0].lower()
    if h.endswith((":443", ":11436")):
        return "https://" + address
    name = h.split(":")[0]
    if not h.startswith("[") and not h.endswith(":11435") and "." in name and re.search(r"[^0-9.]", name):
        home = name.rstrip(".").endswith(HOME_NAMES)
        if home == (h == name):
            raise ValueError(f"write http:// or https:// before {address} (for example https://{address})")
        if not home:
            return "https://" + address
    return "http://" + address


def _windows_roots(router: str) -> None:
    """Windows fetches a public root certificate the first time one of its own programs meets it, and
    Python sees only those that are there: one request of Windows' own, as the installers make
    (Update-RootCertificates). It carries nothing, and its answer is not used."""
    if not _plat.is_windows():
        return
    exe = os.path.join(os.environ.get("SystemRoot") or r"C:\Windows", "System32", "WindowsPowerShell",
                       "v1.0", "powershell.exe")
    try:
        subprocess.run([exe, "-NoProfile", "-NonInteractive", "-Command",
                        "try { Invoke-WebRequest -UseBasicParsing -TimeoutSec 10 -MaximumRedirection 0 "
                        "$env:FOUNDRY_URL_TO_ASK | Out-Null } catch { }"],
                       env={**os.environ, "FOUNDRY_URL_TO_ASK": router.rstrip("/") + "/health"},
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=25,
                       creationflags=_plat.NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        pass


def _connect(router: str, fingerprint: str = "", timeout: float = 30):
    """An http(s) connection to the router, as the installers' own enrolment makes it. A
    fingerprint decides alone (the router's self-signed certificate). Without one an https
    certificate must pass this system's normal check: chain, host name and dates. Every
    connection it makes is checked, not only the first."""
    import http.client
    import ssl
    import urllib.parse
    u = urllib.parse.urlsplit(router)
    if u.scheme != "https":
        return http.client.HTTPConnection(u.hostname, u.port or 80, timeout=timeout)
    if not fingerprint:
        for last in (False, True):
            c = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=timeout,
                                            context=ssl.create_default_context())
            try:
                c.connect()
                return c
            except ssl.SSLCertVerificationError as e:
                c.close()
                if last or not _plat.is_windows():
                    raise NotTrusted(str(e.verify_message or e)) from None
            _windows_roots(router)                  # then once more, with a fresh context
    from .slot_lanes_key import PinnedHTTPS

    class Pinned(PinnedHTTPS):
        def mismatch(self, got: str) -> Exception:
            return OSError("the router's certificate does not match --fingerprint "
                           "(Access → Secrets → Transport shows it)")
    c = Pinned(u.hostname, u.port or 443, fingerprint, timeout)
    c.connect()
    return c


def fetch(out: str, router: str = "", fingerprint: str = "", project: str = "",
          repo_key: bool = False, cfg_path: Optional[Path] = None) -> dict:
    """The enrollment answer again, without keys, read with this machine's coordinator key
    (GET /v1/foundry/control/workstation-enrollment), written to `out` (mode 600). Raises
    NotEnrolled when there is no enrolment here; OSError / RuntimeError when the router cannot
    be reached or refuses."""
    import urllib.parse
    from . import secrets
    st = enrolled(cfg_path)
    key = secrets.get(ENROLLED_KEY) if st["enrolled"] else None
    if not key:
        raise NotEnrolled("this machine is not enrolled yet: run the installer with a code")
    router = (router or st["backend_url"]).rstrip("/")
    project = project or st["project"]
    q = urllib.parse.urlencode([(k, v) for k, v in (("project", project),
                                                    ("repo_key", "true" if repo_key else ""))
                                if v])
    c = _connect(router, fingerprint)
    try:
        c.request("GET", "/v1/foundry/control/workstation-enrollment" + (f"?{q}" if q else ""),
                  headers={"Authorization": "Bearer " + key, "Accept": "application/json",
                           "User-Agent": "foundry-workstation-installer/1"})
        r = c.getresponse()
        raw = r.read()
    finally:
        c.close()
        key = None
    try:
        data = json.loads(raw or b"{}")
    except ValueError:
        data = {}
    if 300 <= r.status < 400:
        raise RuntimeError(REDIRECT)
    if r.status != 200:
        e = data.get("error") or {}
        raise RuntimeError("the router refused: " + ((e.get("message") if isinstance(e, dict)
                                                       else str(e)) or f"HTTP {r.status}"))
    u = urllib.parse.urlsplit(router)
    data["router"] = router
    # how the certificate this answer was read over was checked (_connect); neither over http
    data["tls_pinned"] = fingerprint if u.scheme == "https" else ""
    data["tls_trusted"] = u.scheme == "https" and not fingerprint
    if not data.get("router_http") and u.scheme == "http":
        data["router_http"] = router
    data["keys"] = {}
    _write_private(out, json.dumps(data))
    return {"machine": data.get("machine"), "project": data.get("project"),
            "router_version": data.get("router_version"), "projects": data.get("projects") or [],
            "coding_clients": coding_clients(data)}


def _router_addresses(text: str, toml: bool) -> set:
    """The router addresses a project's file names, scheme://host:port: the coordinator's [foundry]
    url, the media adapter's foundry_url, the Foundry provider's baseURL, and anything on one of the
    router's two ports. Other programs' addresses are none."""
    found = re.findall(r"https?://[^/\s\"']+:1143[56](?![\w.:-])", text)
    if toml:
        try:
            found.append(str((tomllib.loads(text).get("foundry") or {}).get("url") or ""))
        except (tomllib.TOMLDecodeError, AttributeError):
            pass
    else:
        found += re.findall(r'"foundry_url"\s*:\s*"([^"]+)"', text)
        found += re.findall(r'"foundry"\s*:\s*\{.*?"baseURL"\s*:\s*"([^"]+)"', text, re.S)
    return {m.group(0).lower() for m in (re.match(r"https?://[^/\s]+", x) for x in found) if m}


def move_router(router: str, root: str = DEFAULT_ROOT, cfg_path: Optional[Path] = None,
                old: tuple = ()) -> dict:
    """This workstation at another address of its router, one with a trusted certificate: the
    installer's `--router <address> --fingerprint none`, after the router took this machine's own
    key there. Only a person asks for it, never an answer. client.toml (the pinned address and its
    fingerprint go) and, in the files that name the old address, that address and nothing else.
    `old`: addresses this machine had before the installer's apply step (which fills in the new one
    where the client had its default, http://127.0.0.1:11435 on the router's own PC).
    {changed, left}: `left` still name another router address, for the person to look at."""
    from . import config
    router = str(router or "").strip().rstrip("/")
    if not router.startswith("https://"):
        raise ValueError("the new address must be an https one with a trusted certificate")
    cfg = config.load(cfg_path)
    cl, ws = cfg["client"], cfg.get("workspace") or {}
    old = [x for x in {str(x or "").rstrip("/") for x in
                       (cl.get("backend_url"), cl.get("router_https"), *old)} if x and x != router]
    want = {"backend_url": router, "router_https": "", "router_fingerprint": ""}
    out: dict = {"changed": [], "left": []}
    files = [Path(root) / "config" / "foundry-media.json"]
    for name, p in sorted((ws.get("projects") or {}).items()):
        kilo = str(p.get("kilo_config") or str(p.get("game") or "") + "/kilo.jsonc")
        files += [Path(str(ws.get("profiles") or "")) / name / "project.toml", Path(kilo),
                  Path(kilo).with_name("opencode.jsonc"),
                  Path(root) / "config" / f"foundry-media-{name}.json"]
    # the files first: stopped half way, the settings still name the old address and it runs again
    for f in dict.fromkeys(files):
        try:
            text = f.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        new = text
        for x in old:                               # never a part of a longer address
            new = re.sub(re.escape(x) + r"(?![\w.:-])", lambda _m: router, new)
        if new != text:
            real = os.path.realpath(f)              # a link stays a link
            fd, tmp = tempfile.mkstemp(prefix=".moving-", dir=os.path.dirname(real))
            try:                                    # 0600 until it has the old file's rights
                with os.fdopen(fd, "wb") as out_file:
                    out_file.write(new.encode("utf-8"))
                os.chmod(tmp, os.stat(real).st_mode & 0o777)
                os.replace(tmp, real)
            except BaseException:
                os.unlink(tmp)
                raise
            out["changed"].append(str(f))
        if _router_addresses(new, f.suffix == ".toml") - {router.lower()}:
            out["left"].append(str(f))
    if any(cl.get(k) != v for k, v in want.items()):
        cl.update(want)
        out["changed"].insert(0, str(config.save(cfg, cfg_path)))
    return out


def _client_api(path: str, method: str = "GET", body=None, timeout: float = 30):
    from . import config
    from .__main__ import _api
    return _api(config.load(), path, method, body, timeout=timeout)


def update(tag: str) -> dict:
    """Move the deploy checkout to `tag` the client's own way (selfupdate.py: at a gap, the
    coordinator and then the client restarted, rolled back on a failure) instead of a checkout
    under a running coordinator."""
    import urllib.error
    try:
        return _client_api("/api/update/apply", "POST", {"tag": tag}, timeout=60)
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read() or b"{}") or {"error": f"HTTP {e.code}"}
        except ValueError:
            return {"error": f"HTTP {e.code}"}


def restart_with_new_keys() -> dict:
    """After a (re-)enrolment: every running component that holds keys starts again now (it
    reads its secrets at start, so no revoked key is kept), then the client itself."""
    st = _client_api("/api/status", timeout=10)
    done = []
    for c in st.get("components") or []:
        if c.get("name") in KEY_COMPONENTS and c.get("state") in ("running", "starting",
                                                                  "unhealthy"):
            _client_api(f"/api/components/{c['name']}/restart?force=true", "POST", {},
                        timeout=120)
            done.append(c["name"])
    try:
        _client_api("/api/client/restart", "POST", {}, timeout=30)
        done.append("client")
    except OSError:
        pass
    return {"restarted": done}


def asset_pipeline_on(enr: dict) -> bool:
    """The project's asset pipeline is on (the enrolment answer's asset_pipeline; a router
    older than v0.181.312 sends none: off, so no VRAM note)."""
    return enr.get("asset_pipeline") is True


def spec_check(a) -> int:
    """`workstation spec-check`: 0 = go on, 3 = stopped (below the minimum, not accepted)."""
    from . import specs
    enr: dict = {}
    if a.enrollment:
        try:
            with open(a.enrollment, encoding="utf-8") as f:
                enr = json.load(f)
        except (OSError, ValueError):
            enr = {}
    router = a.router or enr.get("router_http") or enr.get("router") or ""
    os_name = "windows" if _plat.is_windows() else "linux"
    if a.json:
        res = specs.check(specs.measure(a.root, router), enr.get("specs"), specs.kind_for(os_name),
                          asset_pipeline_on(enr))
        print(json.dumps(res, indent=1))
        return 0
    ask, interactive, tty = input, sys.stdin.isatty(), None
    if not interactive and not a.no_ask and not _plat.is_windows():
        try:                       # `curl ... | bash`: stdin is the script, the terminal is not
            tty = open("/dev/tty", "r+", encoding="utf-8")
            interactive = True

            def ask(q, _t=tty):
                _t.write(q)
                _t.flush()
                return _t.readline()
        except OSError:
            tty = None
    try:
        return specs.run_check(enr.get("specs"), a.root, router, os_name, asset_pipeline_on(enr),
                               accept=a.install_anyway, interactive=interactive and not a.no_ask,
                               ask=ask, warn_only=a.warn_only)
    finally:
        if tty is not None:
            tty.close()


def main(argv: list[str]) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="foundry-client workstation")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a1 = sub.add_parser("apply", help="store the keys and write client.toml (installer step)")
    a1.add_argument("--enrollment", required=True, help="the enrollment answer (JSON, mode 600)")
    a1.add_argument("--root", default=DEFAULT_ROOT)
    a1.add_argument("--secret-store", default="auto", choices=("auto", "keyring", "file"))
    a2 = sub.add_parser("profile", help="write project.toml and kilo.jsonc (after the clones)")
    a2.add_argument("--enrollment", required=True)
    a2.add_argument("--root", default=DEFAULT_ROOT)
    a3 = sub.add_parser("fetch", help="read the enrollment answer again with this machine's key "
                                      "(repair / upgrade without a code); --check: only say "
                                      "whether this machine is enrolled")
    a3.add_argument("--out", default="")
    a3.add_argument("--router", default="")
    a3.add_argument("--fingerprint", default="")
    a3.add_argument("--project", default="")
    a3.add_argument("--repo-key", action="store_true")
    a3.add_argument("--check", action="store_true")
    a4 = sub.add_parser("update", help="move the deploy checkout to a release the client's own "
                                       "way (Update now)")
    a4.add_argument("--tag", required=True)
    mv = sub.add_parser("move-router", help="this workstation at its router's https address with a "
                                            "trusted certificate; the stored fingerprint goes")
    mv.add_argument("--router", required=True)
    mv.add_argument("--root", default=DEFAULT_ROOT)
    mv.add_argument("--old", action="append", default=[], help="an address this machine had before")
    sub.add_parser("restart", help="restart the running client and its key-holding components "
                                   "(after a re-enrolment)")
    a5 = sub.add_parser("settings", help="merge an installer's client.toml values (a JSON file, "
                                         "no secrets) without undoing edits")
    a5.add_argument("--settings", required=True)
    a5.add_argument("--force", action="append", default=[], metavar="KEY",
                    help="a dotted key (studio.mcp_relay_reader) set from the file even where "
                         "client.toml has a value (v0.181.347)")
    a5.add_argument("--force-all", action="store_true",
                    help="every key of the file set from it even where client.toml has a value "
                         "(v0.181.353, D62: account-setup.ps1 after a change of user)")
    a5.add_argument("--report-change", action="store_true",
                    help="exit 10 when client.toml changed (made or edited), 0 when not "
                         "(v0.181.347: install/slot.ps1 runs it as another account)")
    sc = sub.add_parser("spec-check", help="this machine against the router's recommended specs "
                                           "(installer step; v0.181.312)")
    sc.add_argument("--enrollment", default="", help="the enrollment answer (its specs and router)")
    sc.add_argument("--root", default=DEFAULT_ROOT, help="the install folder (its drive's free disk)")
    sc.add_argument("--router", default="")
    sc.add_argument("--install-anyway", action="store_true",
                    help="go on below the recommended minimum")
    sc.add_argument("--warn-only", action="store_true",
                    help="a machine already in service (repair, update): never stop")
    sc.add_argument("--json", action="store_true", help="print the result as JSON (no prompt)")
    sc.add_argument("--no-ask", action="store_true",
                    help="never ask (below the minimum without --install-anyway: exit 3)")
    e = sub.add_parser("export", help="pack this workstation's work into one encrypted file")
    e.add_argument("--out", required=True)
    e.add_argument("--passphrase-stdin", action="store_true")
    e.add_argument("--keep-active", action="store_true",
                   help="do not hand the project over (default: this workstation steps down)")
    i = sub.add_parser("import", help="unpack an export onto this (new) workstation")
    i.add_argument("file")
    i.add_argument("--root", default=DEFAULT_ROOT)
    i.add_argument("--passphrase-stdin", action="store_true")
    a = ap.parse_args(argv)
    if a.cmd in ("apply", "profile"):
        with open(a.enrollment, encoding="utf-8") as f:
            enr = keep_address(json.load(f))
        try:
            res = apply(enr, a.root, a.secret_store) if a.cmd == "apply" \
                else write_profile(enr, a.root)
        except NotEnrolled as ex:
            print(f"error: {ex}", file=sys.stderr)
            return 3
        except OtherUser as ex:                              # one user per machine (D28)
            print(f"error: {ex}", file=sys.stderr)
            return 5
        print(json.dumps(res, indent=2))
        return 0
    if a.cmd == "fetch":
        if a.check:                      # no value: enrolled?, its projects, the router address
            st = enrolled()
            print(json.dumps({**st, **(pinned_router() if st["enrolled"] else {})}))
            return 0 if st["enrolled"] else 3
        if not a.out:
            print("error: --out FILE", file=sys.stderr)
            return 2
        try:
            print(json.dumps(fetch(a.out, a.router, a.fingerprint, a.project, a.repo_key)))
        except NotEnrolled as ex:
            print(f"error: {ex}", file=sys.stderr)
            return 3
        except (OSError, RuntimeError) as ex:
            print(f"error: {ex}", file=sys.stderr)
            return 4
        return 0
    if a.cmd == "spec-check":
        return spec_check(a)
    if a.cmd == "settings":
        with open(a.settings, encoding="utf-8-sig") as f:      # PowerShell may write a BOM
            want = json.load(f)
        from . import config
        cp = Path(config.config_path())
        try:
            before = cp.read_bytes()
        except OSError:
            before = None
        out = merge_settings(want, force=tuple(a.force), force_all=a.force_all)
        try:
            changed = cp.read_bytes() != before
        except OSError:
            changed = True
        print(json.dumps({**out, "changed": changed}))
        return 10 if a.report_change and changed else 0
    if a.cmd == "move-router":
        try:
            print(json.dumps(move_router(a.router, a.root, old=a.old)))
        except (OSError, ValueError) as ex:
            print(f"error: {ex}", file=sys.stderr)
            return 4
        return 0
    if a.cmd in ("update", "restart"):
        try:
            res = update(a.tag) if a.cmd == "update" else restart_with_new_keys()
        except OSError:
            print(json.dumps({"error": "the Foundry Client is not running"}))
            return 3
        print(json.dumps(res))
        return 1 if res.get("error") else 0
    from . import move
    return move.main(a)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
