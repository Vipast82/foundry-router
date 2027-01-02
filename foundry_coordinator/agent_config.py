"""The first `opencode.jsonc` of an OpenCode project folder (v0.181.247).

    foundry-coordinator agent-config PROJECT                      dry run: print the file
    foundry-coordinator agent-config PROJECT --apply              write it (never overwrites)
    foundry-coordinator agent-config PROJECT --provider-from FILE take provider.foundry from
                                                                  FILE (a kilo.jsonc, an
                                                                  opencode.jsonc or the router's
                                                                  provider export)

After this file exists, everything the coordinator does to Kilo's file it does to this one
with the same code (kilo_config.regenerate, the per-track files, skills allows): OpenCode
reads the same `agent.<name>.permission`, `mcp`, `instructions` and `snapshot` keys, and
OpenCode 2.x still reads those 1.x forms (opencode.ai/v2/migrate-v1).

What the file always holds, and doctor / preflight check:
  share "disabled"          sessions are never uploaded
  autoupdate false          (2.x also: update "disable") the version only changes by hand
  enabled_providers         only "foundry": no OpenCode Zen or other provider fallback
  provider.foundry          the router's OpenAI-compatible endpoint; the key is read from the
                            server's environment ({env:FOUNDRY_KEY_OPENCODE}), never written;
                            headers of the source are left out and named (`left_out`)
  subagent_depth 1          (2.x: experimental.subagent_depth) helpers start no helpers
  snapshot false            no snapshot question to a person
  automations false         (2.x, v0.181.298) OpenCode 2.4.0 runs automations (timer, cron,
                            MCP event) unless this is false; they would start sessions the
                            coordinator never sees. Left out for a server known to be older
                            than 2.4.0, where the key does not exist (opt-in flag) and the
                            config allows no unknown top-level key
  agent stubs               every agent the role rules name, so regenerate can fill their
                            permission blocks (it never creates agents)
  mcp                       the remote servers the coordinator switches per sprint
                            (Media_Gen) and the local Blender / Roblox Studio / foundry-media
                            servers, copied from Kilo's config; each starts off. A local one
                            is on only while its [automation] opencode_mcp_* switch is on
                            (v0.181.256): Kilo is using them, so by default OpenCode never
                            opens a second client to them
Nothing Kilo-only is written (OpenCode rejects unknown top-level keys).
"""

from __future__ import annotations

import copy
import json
import os
from typing import Optional

from foundry_automation import agent_backends as AB
from foundry_automation import jsonc
from foundry_automation import role_rules as RR


class AgentConfigError(RuntimeError):
    pass


def _without_headers(node, at: str, left_out: list):
    """A copy without any block of HTTP headers, at any depth; their names (no values) go to `left_out`."""
    if isinstance(node, list):
        return [_without_headers(x, at, left_out) for x in node]
    if not isinstance(node, dict):
        return node
    out = {}
    for k, v in node.items():
        if str(k).lower().endswith("headers"):
            left_out += [f"{at}{k}.{n}" for n in v] if isinstance(v, dict) else [f"{at}{k}"]
        else:
            out[k] = _without_headers(v, f"{at}{k}.", left_out)
    return out


def provider_block(source_text: str = "", source_path: str = "",
                   key_env: str = AB.OPENCODE.key_env, left_out: Optional[list] = None) -> dict:
    """provider.foundry from a Kilo / OpenCode config or the router's export, with the API
    key pointed at OpenCode's own variable. Only an {env:...} reference is ever kept: a
    literal key in the source is dropped, not copied. Headers can hold a key too: they are
    never copied, and their names are added to `left_out`."""
    if not source_text and source_path:
        with open(source_path, encoding="utf-8") as f:
            source_text = f.read()
    if not source_text:
        raise AgentConfigError("no provider source: pass --provider-from (a kilo.jsonc or the "
                               "router's Kilo provider config export)")
    data = jsonc.parse(source_text)
    prov = ((data or {}).get("provider") or (data or {}).get("providers") or {}).get("foundry")
    if not isinstance(prov, dict):
        raise AgentConfigError("the source has no provider.foundry block")
    prov = _without_headers(copy.deepcopy(prov), "", left_out if left_out is not None else [])
    opts = dict(prov.get("options") or {})
    opts["apiKey"] = "{env:" + key_env + "}"
    prov["options"] = opts
    prov.setdefault("npm", "@ai-sdk/openai-compatible")
    prov.setdefault("name", "Foundry Router")
    # Kilo-only model keys OpenCode's schema does not know are left as they are: model
    # entries are open objects in both 1.x and 2.x (2.x ignores attachment/reasoning and
    # reads image input from modalities, which the router export always writes)
    prov.pop("whitelist", None)
    prov.pop("blacklist", None)
    return prov


def _agent_names(role_rules: Optional[dict]) -> list[str]:
    out = []
    for role in RR.RULE_ROLES:
        name = RR.normalize(role, (role_rules or {}).get(role)).get("agent")
        if name and name not in out:
            out.append(name)
    return out


def opencode_config(*, provider: dict, implementer: str, dialect: str = "oc2",
                    role_rules: Optional[dict] = None, default_agent: str = "build",
                    subagents: tuple = (), instructions: tuple = (),
                    opencode_version: str = "") -> dict:
    """The config object (see the module docstring for why each key is there)."""
    if dialect not in AB.DIALECTS:
        raise AgentConfigError(f"dialect must be one of {AB.DIALECTS}")
    model = f"foundry/{implementer}" if implementer else ""
    cfg: dict = {"$schema": AB.OPENCODE.schema_url, "share": "disabled", "autoupdate": False}
    if dialect == "oc2":
        cfg["update"] = "disable"
    cfg.update({"enabled_providers": ["foundry"], "provider": {"foundry": provider}})
    if model:
        cfg["model"] = model
        cfg["small_model"] = model
    cfg["default_agent"] = default_agent
    cfg["snapshot"] = False
    if dialect == "oc2" and AB.automations_default_on(opencode_version):
        cfg["automations"] = False
    if dialect == "oc2":
        cfg["experimental"] = {"subagent_depth": 1}
    else:
        cfg["subagent_depth"] = 1
    agents: dict = {default_agent: {"mode": "primary"}}
    for name in _agent_names(role_rules):
        if name in agents:
            continue
        agents[name] = {"mode": "subagent" if name in subagents else "primary"}
    cfg["agent"] = agents
    cfg["mcp"] = {}
    if instructions:
        cfg["instructions"] = list(instructions)
    return cfg


def remote_mcp_blocks(global_path: Optional[str] = None) -> dict:
    """v0.181.249: the remote MCP servers the coordinator switches per sprint (Media_Gen),
    copied from the global Kilo config so an OpenCode project can reach them: kilo_config
    only flips `enabled`, and a name with no block of its own was written as
    {"enabled": true} with no url (Kilo reads the rest from its global config, OpenCode
    has none). Only type, url and timeout are copied (never headers or tokens); each starts
    off, and the track/session config turns it on for the sprints that need it."""
    from foundry_automation import service_map as SM
    out: dict = {}
    merged = SM.merged_mcp(global_path=global_path)
    for name in SM.CONTROLLED_MCP:
        srv = merged.get(name) or {}
        if srv.get("type") != "remote" or not str(srv.get("url") or "").startswith(
                ("http://", "https://")):
            continue
        blk = {"type": "remote", "url": str(srv["url"]), "enabled": False}
        if isinstance(srv.get("timeout"), int):
            blk["timeout"] = srv["timeout"]
        out[name] = blk
    return out


def local_mcp_blocks(sources: tuple = (), global_path: Optional[str] = None,
                     allowed: Optional[dict] = None) -> dict:
    """v0.181.256: the local MCP servers Kilo runs for Studio, Blender and images
    (agent_backends.OPENCODE_LOCAL_MCP), copied from Kilo's global config and the given
    project files (a kilo.jsonc; later files win) so OpenCode lists them. Only type, command
    and timeout are copied (never environment values or headers). Each is `enabled` only
    when its [automation] opencode_mcp_* switch is on (`allowed`, {name: bool}); off by
    default, because Kilo is using these servers and OpenCode must not open a second client."""
    from foundry_automation import service_map as SM
    merged = SM.merged_mcp(global_path=global_path)
    for src in sources:
        if src and os.path.exists(src):
            for k, v in SM.merged_mcp(project_path=src, global_path="").items():
                merged.setdefault(k, {}).update(v)
    allowed = allowed or {}
    out: dict = {}
    for names in AB.OPENCODE_LOCAL_MCP.values():
        for name in names:
            srv = merged.get(name) or {}
            cmd = srv.get("command")
            if srv.get("type") != "local" or not isinstance(cmd, list) or not cmd or                     not all(isinstance(a, str) for a in cmd):
                continue
            blk = {"type": "local", "command": list(cmd), "enabled": bool(allowed.get(name))}
            if isinstance(srv.get("timeout"), int):
                blk["timeout"] = srv["timeout"]
            out[name] = blk
    return out


def local_mcp_allowed(profile) -> dict:
    """{server: allowed} from the profile's [automation] opencode_mcp_* switches."""
    from .automation import get as auto_get
    return AB.opencode_local_mcp_on(lambda k: auto_get(profile, k))


def target_path(profile) -> str:
    from .kilo_config import kilo_path
    return kilo_path(profile)


def installed_version() -> str:
    """`opencode --version` on this machine ('' when it is not installed or does not answer)."""
    import shutil
    import subprocess
    exe = next((shutil.which(b) for b in AB.OPENCODE.binaries if shutil.which(b)), None)
    if not exe:
        return ""
    try:
        r = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=15,
                           encoding="utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError):
        return ""
    return (r.stdout or "").strip() if r.returncode == 0 else ""


def write(profile, *, provider_from: str = "", dialect: str = "", apply: bool = False,
          role_rules: Optional[dict] = None, mcp_from: Optional[str] = None,
          opencode_version: Optional[str] = None) -> dict:
    """Build (and with apply, write) the project's opencode.jsonc. Refuses to overwrite an
    existing file: after the first write the coordinator edits it in place.
    `opencode_version` (None = ask `opencode --version` here; '' = unknown) decides whether
    "automations": false is written (2.4.0 and later, or unknown)."""
    client = getattr(profile, "client", None) or {}
    if client.get("kind") != "opencode":
        raise AgentConfigError(f"project {profile.id}: [client] kind is not opencode")
    path = target_path(profile)
    if dialect not in AB.DIALECTS:
        dialect = str(client.get("api") or "")
        if dialect not in AB.DIALECTS:
            dialect = "oc2"                    # the current OpenCode line
    src = provider_from
    if not src:
        raise AgentConfigError("pass --provider-from: a kilo.jsonc (its provider.foundry is "
                               "copied with the key reference changed) or the router's export")
    left_out: list = []
    prov = provider_block(source_path=src, left_out=left_out)
    rules = role_rules if role_rules is not None else (
        (getattr(profile, "raw", None) or {}).get("role_rules"))
    impl = ""
    try:
        impl = profile.persona("implementer", "")
    except Exception:                                            # noqa: BLE001
        impl = ""
    from . import skills_install
    helpers = (getattr(profile, "raw", None) or {}).get("helpers") or {}
    subs = tuple(x for x in (helpers.get("agent"),) if x)
    if opencode_version is None:
        opencode_version = installed_version()
    cfg = opencode_config(provider=prov, implementer=impl, dialect=dialect, role_rules=rules,
                          default_agent=str(client.get("agent") or AB.OPENCODE.default_agent),
                          subagents=subs, opencode_version=opencode_version or "")
    cfg["mcp"] = remote_mcp_blocks(mcp_from)
    # v0.181.256: Blender, Roblox Studio and foundry-media, listed switched off unless the
    # project's [automation] opencode_mcp_* switch is on
    try:
        allowed = local_mcp_allowed(profile)
    except Exception:                                            # noqa: BLE001
        allowed = {}
    cfg["mcp"].update(local_mcp_blocks(
        (src, os.path.join(str(getattr(profile, "workspace", "") or ""), "kilo.jsonc")),
        global_path=mcp_from, allowed=allowed))
    text = "// written by foundry-coordinator agent-config; the coordinator edits it in place\n" \
           + json.dumps(cfg, indent=2) + "\n"
    out = {"path": path, "dialect": dialect, "agents": list(cfg["agent"]), "applied": False,
           "skills_target": skills_install.settings(profile)["target"],
           "models": sorted((prov.get("models") or {}).keys()),
           "left_out": left_out}           # headers of the source: whoever needs them writes them in
    if not apply:
        out["text"] = text                     # holds only the {env:...} key reference
        return out
    if os.path.exists(path):
        raise AgentConfigError(f"{path} exists: the coordinator edits it in place "
                               f"(kilo-config); move it aside to write a new one")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    jsonc.parse(open(tmp, encoding="utf-8").read())
    os.replace(tmp, path)
    out["applied"] = True
    return out


__all__ = ["AgentConfigError", "provider_block", "opencode_config", "write", "target_path",
           "installed_version",
           "remote_mcp_blocks", "local_mcp_blocks", "local_mcp_allowed"]
