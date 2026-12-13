"""The agent CLIs the stack can drive: Kilo Code and OpenCode.

One `BackendSpec` per product holds what differs between them: binary names, the
`serve` command line and its port, the server's auth variables, config file names
and folders, the skills and rules folders, protected paths, default agents, the
tools only that product has, the router client key and the training source name.
The Foundry Client, the coordinator, the automation schema and training all read
these, so a literal like "kilo.jsonc" or "KILO_SERVER_PASSWORD" lives here once.

The Kilo spec holds exactly the values the stack used before OpenCode support
(v0.181.246): reading it changes nothing for Kilo.

A backend speaks an HTTP *dialect*:
  oc1   the opencode 1.x server (`/session`, `/session/{id}/prompt_async`, ...).
        Kilo CLI 7.x is oc1 plus extras (`/config/effective`, ...); OpenCode 1.19 is oc1.
  oc2   the OpenCode 2.x server (`/api/*`). A future Kilo on the 2.x base would be oc2.
`dialect = "auto"` means: ask the server (`GET /api/info` answers on oc2 only).

No imports from the coordinator or the client: this module is a leaf (one guarded,
lazy exception: client_opencode_port reads the Foundry Client's settings file when the
client is importable).
"""

from __future__ import annotations

from dataclasses import dataclass, field

DIALECTS = ("oc1", "oc2")
KINDS = ("kilo", "opencode")


@dataclass(frozen=True)
class BackendSpec:
    kind: str                          # "kilo" | "opencode"
    label: str                         # shown in the UI
    binaries: tuple                    # names find_binary looks up on PATH
    npm_fallbacks: tuple               # where npm -g puts them
    default_port: int
    password_env: str                  # the server's Basic-auth password variable
    username_env: str
    default_username: str
    serve_env: dict = field(default_factory=dict)   # always set on the server process
    config_names: tuple = ()           # project config files, the first is the one written
    global_config_dir: str = ""        # ~-relative
    schema_url: str = ""
    skills_dir: str = ""               # workspace-relative
    rules_dir: str = ""
    protected: tuple = ()              # globs no session may edit (config files, own folder)
    scratch: tuple = ()                # globs a recovery may delete (the CLI's own folder)
    default_agent: str = ""            # the primary agent a session runs as
    helper_subagent: str = "explore"   # the built-in read-only subagent
    only_tools: tuple = ()             # tools only this product has (session denies)
    client_key: str = ""               # router client-key name of its worker traffic
    key_env: str = ""                  # env var its config reads the router key from
    training_source: str = ""
    dialect: str = "oc1"               # default; "auto" = detect
    npm_package: str = ""

    @property
    def config_name(self) -> str:
        return self.config_names[0] if self.config_names else ""

    def global_config_paths(self) -> list[str]:
        if not self.global_config_dir:
            return []
        return [f"{self.global_config_dir}/{n}" for n in self.config_names]


# Kilo-only built-in tools that sessions deny (role_rules.UNUSED_SESSION_TOOLS keeps its own
# list for Kilo, unchanged; this copy is what an OpenCode session must NOT be sent, since
# OpenCode has none of them).
KILO = BackendSpec(
    kind="kilo", label="Kilo Code",
    binaries=("kilo", "kilo.cmd"),
    npm_fallbacks=("~/AppData/Roaming/npm/kilo.cmd", "~/.npm-global/bin/kilo"),
    default_port=4096,
    password_env="KILO_SERVER_PASSWORD", username_env="KILO_SERVER_USERNAME",
    default_username="kilo",
    serve_env={"KILO_DISABLE_EXTERNAL_SKILLS": "true"},
    config_names=("kilo.jsonc", "kilo.json"),
    global_config_dir="~/.config/kilo",
    schema_url="https://app.kilo.ai/config.json",
    skills_dir=".kilo/skills", rules_dir=".kilo/rules",
    protected=("kilo.jsonc", "kilo.json", ".kilo/*"),
    scratch=(".kilo/*", ".kilo/**"),
    default_agent="code", helper_subagent="explore",
    client_key="kilo", key_env="FOUNDRY_KEY_KILO",
    training_source="kilo", dialect="oc1", npm_package="@kilocode/cli",
)

# OpenCode (anomalyco/opencode, formerly sst/opencode). 2.x is the current line (2.5.1 is
# pinned since v0.181.303, npm @opencode/cli); 1.19.x (npm opencode-ai) speaks oc1 like Kilo.
# The two cannot be installed side by side (both are `opencode`), so the dialect is detected.
# Port: 4120 since v0.181.303, outside the 4097-4116 a Kilo daemon / Kilo console started
# with --port 0 scans (KILO_DAEMON_SCAN); setups made before keep 4097 (OPENCODE_LEGACY_PORT,
# opencode_fallback_port and foundry_client.config.load).
OPENCODE = BackendSpec(
    kind="opencode", label="OpenCode",
    binaries=("opencode", "opencode.cmd", "opencode.exe"),
    npm_fallbacks=("~/AppData/Roaming/npm/opencode.cmd", "~/.npm-global/bin/opencode",
                   "~/.opencode/bin/opencode"),
    default_port=4120,
    # 2.x reads OPENCODE_PASSWORD and still accepts the 1.x name; we set both (see serve_env_for)
    password_env="OPENCODE_SERVER_PASSWORD", username_env="OPENCODE_SERVER_USERNAME",
    default_username="opencode",
    serve_env={
        # never read ~/.claude/skills, .claude/skills, .agents/skills or CLAUDE.md: the
        # workstation and the game repo have .claude folders for Claude Code itself
        # (skill discovery: OPENCODE_DISABLE_EXTERNAL_SKILLS / _CLAUDE_CODE_SKILLS; rules:
        # OPENCODE_DISABLE_CLAUDE_CODE also skips every CLAUDE.md). Sharing has no env switch:
        # the config renderer always writes "share": "disabled".
        "OPENCODE_DISABLE_EXTERNAL_SKILLS": "true",
        "OPENCODE_DISABLE_CLAUDE_CODE_SKILLS": "true",
        "OPENCODE_DISABLE_CLAUDE_CODE": "true",
        "OPENCODE_DISABLE_AUTOUPDATE": "true",
        # no free OpenCode Zen models next to the Foundry provider (2.x)
        "OPENCODE_DISABLE_FREE_MODELS": "true",
    },
    config_names=("opencode.jsonc", "opencode.json"),
    global_config_dir="~/.config/opencode",
    schema_url="https://opencode.ai/config.json",
    skills_dir=".opencode/skills", rules_dir=".opencode/rules",
    protected=("opencode.jsonc", "opencode.json", ".opencode/*"),
    scratch=(".opencode/*", ".opencode/**"),
    default_agent="build", helper_subagent="explore",
    client_key="opencode", key_env="FOUNDRY_KEY_OPENCODE",
    training_source="opencode", dialect="auto", npm_package="@opencode/cli",
)

SPECS = {"kilo": KILO, "opencode": OPENCODE}


def spec(kind: str) -> BackendSpec:
    """The spec of an agent client kind; anything else (fake, scripted, "") is Kilo, which
    is what the stack assumed before there was a choice."""
    return SPECS.get(str(kind or "kilo").strip().lower(), KILO)


def is_agent_kind(kind: str) -> bool:
    return str(kind or "").strip().lower() in SPECS


def serve_env_for(s: BackendSpec, password: str = "") -> dict:
    """Environment for the server process: the spec's fixed variables plus the password
    under every name that product reads (OpenCode 2.x: OPENCODE_PASSWORD)."""
    env = dict(s.serve_env)
    if password:
        env[s.password_env] = password
        if s.kind == "opencode":
            env["OPENCODE_PASSWORD"] = password
    return env


def all_protected() -> tuple:
    """Config files and folders of every backend: a session of either may edit none."""
    out: list = []
    for s in SPECS.values():
        for p in s.protected:
            if p not in out:
                out.append(p)
    return tuple(out)


def all_config_names() -> tuple:
    out: list = []
    for s in SPECS.values():
        for n in s.config_names:
            if n not in out:
                out.append(n)
    return tuple(out)


# -- permission dialects -------------------------------------------------------------------
# The coordinator writes Kilo / opencode 1.x rules: [{permission, pattern, action}], last
# match wins. OpenCode 2.x takes [{action, resource, effect}], also last match wins, with
# some tools renamed (docs: opencode.ai/docs/permissions, migrate-v1 "Permissions and tools").
OC2_ACTION = {"bash": "shell", "task": "subagent", "write": "edit", "patch": "edit",
              "multiedit": "edit", "apply_patch": "edit"}


# What every OpenCode session is denied on top of the coordinator's rules (the role rules
# already deny Kilo's own config; these are OpenCode's): its config files and folder, and
# shell commands that would print its server password. Appended last, so they win.
OPENCODE_GUARD = (
    [{"permission": p, "pattern": f, "action": "deny"}
     for p in ("edit", "write", "patch", "multiedit", "apply_patch")
     for f in ("opencode.jsonc", "*/opencode.jsonc", "opencode.json", "*/opencode.json",
               ".opencode/*", "*/.opencode/*")]
    + [{"permission": "bash", "pattern": p, "action": "deny"}
       for p in ("*OPENCODE_SERVER_PASSWORD*", "*OPENCODE_PASSWORD*", "*FOUNDRY_KEY_OPENCODE*")])


# v0.181.298: OpenCode 2.4+/2.5 built-in tools that its base policy allows ("*" allow is the
# first rule of every agent: opencode.ai/v2/docs/permissions) and no coordinator session may
# use. Names from the 2.4.0 / 2.5.0 release notes and the v2 tools / permissions docs
# (checked 2026-12-12):
#   generate_image    2.4.0 rename of experimental_image_generate; active while a provider
#                     offers an image model (permission action generate_image)
#   generate_video    2.4.0; active while a provider offers a video model
#   artifact_publish  2.4.x/2.5.0; publishes to Vercel / Cloudflare when configured
#   automation*       2.4.0 "the automation tools" (exact ids not documented: a glob)
#   browser           the desktop app's attached browser ("a browser deny with * removes
#                     the catalog")
# Sent FIRST in every OpenCode 2.x session's rules, so a role that needs one allows it with an
# `extra` rule in its role rules (last match wins). OpenCode 1.x and Kilo have none of these.
# Not denied: Code Mode `execute` (denying it removes Code Mode) and its agent()/llm()/
# classify (behind flags / decision models).
OPENCODE_BUILTIN_DENY = tuple(
    {"permission": p, "pattern": "*", "action": "deny"}
    for p in ("generate_image", "generate_video", "artifact_publish", "automation*", "browser"))

# v0.181.298: the versions each agent server / Studio MCP is installed and run with.
# Preflight and doctor WARN (never fail) outside the range. v0.181.303 (Victor): raised to
# the new pins with no separate pilot ("problems show up in normal sprints"); each range is
# the pinned version and must equal it (tests/test_pins_agree_v303.py):
#   kilo              install/pins.env KILO_VERSION
#   opencode          install/pins.env OPENCODE_VERSION (2.x line)
#   robloxstudio-mcp  install/pins.env MCP_VERSION = mcp_stdio.COMMUNITY_PACKAGE (and AU's
#                     kilo.jsonc: Studio refuses mixed versions with HTTP 426)
TESTED_VERSIONS: dict = {
    "kilo": ("7.8.40", "7.8.40"),
    "opencode": ("2.5.1", "2.5.1"),
    "robloxstudio-mcp": ("3.6.0", "3.6.0"),
}
TESTED_LABELS = {"kilo": "Kilo", "opencode": "OpenCode", "robloxstudio-mcp": "robloxstudio-mcp"}

# `kilo daemon` / `kilo console` started with --port 0 scan these ports (kilo.ai docs,
# cli-runtime). OpenCode's default was 4097, the first of them, until v0.181.303; it is 4120
# (OPENCODE.default_port) now, outside the range.
KILO_DAEMON_SCAN = range(4097, 4117)

# v0.181.303 (Victor: "his existing project keeps 4097 until he changes it in its
# settings"): the OpenCode port of setups made before the default moved to 4120. The Foundry
# Client keeps it for a client.toml whose [components.opencode] table names no port
# (foundry_client.config.load), and passes its OpenCode port to the coordinator it starts in
# OPENCODE_PORT_ENV, which a project with no client url and no [automation] opencode_port
# connects to (opencode_fallback_port). An explicit port is never rewritten.
OPENCODE_LEGACY_PORT = 4097
OPENCODE_PORT_ENV = "FOUNDRY_OPENCODE_PORT"


def _port(v) -> int:
    try:
        n = int(str(v).strip())
    except (TypeError, ValueError):
        return 0
    return n if 1 <= n <= 65535 else 0


def client_opencode_port(path=None) -> int:
    """The OpenCode port in this machine's Foundry Client settings (client.toml at `path`,
    default the client's own; foundry_client.config.peek, the legacy-4097 rule included,
    never writes). 0 when there is no such file, it cannot be read, or the client package
    is not importable here (the router image)."""
    try:
        from pathlib import Path
        from foundry_client import config as client_config
        p = Path(path) if path else client_config.config_path()
        if not p.is_file():
            return 0
        return _port(((client_config.peek(p).get("components") or {}).get("opencode")
                      or {}).get("port"))
    except Exception:                                            # noqa: BLE001
        return 0


def opencode_fallback_port(setting=0, env=None, client_port=None) -> int:
    """The OpenCode server port a project connects to when its client table names no url:
    its [automation] opencode_port when set (1-65535); else the Foundry Client's OpenCode
    port, which the client passes to the coordinator it starts (OPENCODE_PORT_ENV: 4120 on a
    new install, 4097 on one set up before v0.181.303); else, for a coordinator started some
    other way (the shell, a pilot, a pre-v0.181.303 client), the port in this machine's
    client.toml (`client_port`, default client_opencode_port()); else OPENCODE_LEGACY_PORT,
    the port every such project used before."""
    import os
    got = _port(setting)
    if got:
        return got
    got = _port((os.environ if env is None else env).get(OPENCODE_PORT_ENV))
    if got:
        return got
    got = _port(client_opencode_port() if client_port is None else client_port)
    return got or OPENCODE_LEGACY_PORT


def parse_version(v) -> tuple:
    """(major, minor, patch) from '7.8.32', 'v2.3.2', 'opencode 2.5.1', '3.4.2-beta'; () when
    there is no version in the text."""
    import re
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", str(v or ""))
    if not m:
        return ()
    return tuple(int(x or 0) for x in m.groups())


def tested_version_check(product: str, version) -> tuple:
    """(status, check, detail) for a product's installed version against TESTED_VERSIONS:
    PASS inside the tested range, WARN older / newer / unknown (never FAIL)."""
    lo, hi = TESTED_VERSIONS[product]
    label = TESTED_LABELS.get(product, product)
    name = f"{product} version"
    got = parse_version(version)
    tested = lo if lo == hi else f"{lo} .. {hi}"
    if not got:
        return ("WARN", name, f"{label} version unknown ({version!r}); tested with {tested}")
    shown = ".".join(str(x) for x in got)
    if got < parse_version(lo):
        return ("WARN", name, f"{label} {shown} is older than the tested {tested}; "
                              f"update it or expect differences")
    if got > parse_version(hi):
        return ("WARN", name, f"{label} {shown} is newer than the tested {tested}; it may "
                              f"work, but nothing was piloted on it yet")
    return ("PASS", name, f"{label} {shown} (tested)")


def automations_default_on(version) -> bool:
    """OpenCode 2.4.0 turned automations on by default (top-level "automations": false turns
    them off); before that they were an opt-in experimental flag. Unknown version: True."""
    got = parse_version(version)
    return not got or got >= (2, 4, 0)


def oc2_rules(rules) -> list[dict]:
    """1.x session rules -> 2.x rules, order kept (so the same rule still wins)."""
    out = []
    for r in rules or []:
        if not isinstance(r, dict):
            continue
        perm = str(r.get("permission") or "*")
        out.append({"action": OC2_ACTION.get(perm, perm),
                    "resource": str(r.get("pattern") or "*"),
                    "effect": str(r.get("action") or "ask")})
    return out


def oc1_rules(rules) -> list[dict]:
    """2.x rules -> 1.x shape (for code that reads rules back); 2.x names kept as they are
    except shell/subagent, which map back to bash/task."""
    back = {"shell": "bash", "subagent": "task"}
    out = []
    for r in rules or []:
        if isinstance(r, dict):
            a = str(r.get("action") or "*")
            out.append({"permission": back.get(a, a), "pattern": str(r.get("resource") or "*"),
                        "action": str(r.get("effect") or "ask")})
    return out


__all__ = ["OPENCODE_GUARD", "OPENCODE_BUILTIN_DENY", "TESTED_VERSIONS", "KILO_DAEMON_SCAN",
           "OPENCODE_LEGACY_PORT", "OPENCODE_PORT_ENV", "opencode_fallback_port",
           "client_opencode_port",
           "parse_version", "tested_version_check", "automations_default_on", "oc2_rules", "oc1_rules", "OC2_ACTION", "BackendSpec", "KILO", "OPENCODE", "SPECS", "DIALECTS", "KINDS", "spec",
           "is_agent_kind", "serve_env_for", "all_protected", "all_config_names",
           "OPENCODE_LOCAL_MCP", "opencode_local_mcp_on", "is_opencode_config"]


# v0.181.256: the local MCP servers an OpenCode project's config lists switched off, and the
# [automation] switch that lets OpenCode sessions start each (off by default: Kilo is using
# them, and a second MCP client to Studio or Blender would fight it).
OPENCODE_LOCAL_MCP: dict[str, tuple] = {
    "opencode_mcp_blender": ("blender-mcp",),
    "opencode_mcp_studio": ("Roblox_Studio", "robloxstudio-mcp"),
    "opencode_mcp_foundry_media": ("foundry-media",),
}


def opencode_local_mcp_on(get) -> dict:
    """{server name: allowed} from an [automation] getter `get(key)` (missing = off)."""
    out: dict = {}
    for key, names in OPENCODE_LOCAL_MCP.items():
        try:
            on = bool(get(key))
        except Exception:                                        # noqa: BLE001
            on = False
        for n in names:
            out[n] = on
    return out


def is_opencode_config(path: str) -> bool:
    """True for an OpenCode config file name (opencode.json / opencode.jsonc)."""
    import os
    return os.path.basename(str(path or "")).lower() in ("opencode.json", "opencode.jsonc")
