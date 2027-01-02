"""The "Owner" agent for Kilo and for OpenCode, written into the user's own (global) config
(v0.181.383, phase 1 of docs/plans/OWNER_SEAT_PLAN.md; the router side is owner_door.py).

    foundry-client owner-agent --dry-run     what would be written, as a diff
    foundry-client owner-agent               write it (a backup of each file first)
    foundry-client owner-agent --remove      take Foundry's own entries out again

Three entries go into `kilo.jsonc` / `opencode.jsonc` of the user's config folder, and nothing
else in the file is touched (comments and formatting stay as they were):

  provider.foundry-owner   the router as an OpenAI-compatible provider with one model, the
                           persona Foundry-Owner (Sonnet, then GPT)
  mcp.foundry-owner        the router's Owner tools (<router>/mcp/owner), no OAuth
  agent.owner              the agent: its prompt, that model, and what it may do unasked

The global config, not a game's folder: the Owner is not tied to one game, and Kilo refuses
`{env:NAME}` in a project's config (a project is untrusted there).

The key is never written. Both entries that need it say `{env:FOUNDRY_OWNER_KEY}`, which Kilo
and OpenCode fill in from the environment of the program that reads the file. You make the
key on the router (Access, Clients & Keys, Add a client, for: owner) and set the variable
yourself. Unset, both programs send an empty key and the
router answers 401.

What the agent may do unasked: read files, search, keep its to-do list, and call the Owner
tools that only read (READ_TOOLS, the router's own list). Everything else asks first: file
edits, the shell, fetching a web page, every other tool of any tool server, and every Owner
tool that changes something. Whatever the agent's screen answers, a change at the Owner door
still waits for a card on the router's page.

The form is the one Kilo 7.8 and OpenCode 2.3 to 2.6 both read (`agent.<name>.permission` as
an object, `mcp.<name>` with `type`, `enabled`, `headers`): Kilo refuses OpenCode 2's own
rule arrays, and OpenCode 2 still reads this one.
"""

from __future__ import annotations

import difflib
import json
import os
import re
import stat
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

from foundry_automation import jsonc

NAME = "foundry-owner"            # the provider's id and the tool server's name
AGENT = "owner"
PERSONA = "Foundry-Owner"
KEY_ENV = "FOUNDRY_OWNER_KEY"
CHAT_KEY_ENV = "FOUNDRY_OWNER_KEY_CHAT"     # chat_entries: another key, for the chat alone
MCP_PATH = "/mcp/owner"
KINDS = ("kilo", "opencode")
LABEL = {"kilo": "Kilo", "opencode": "OpenCode"}
SCHEMA = {"kilo": "https://app.kilo.ai/config.json", "opencode": "https://opencode.ai/config.json"}
FILES = {"kilo": ("kilo.jsonc", "kilo.json"), "opencode": ("opencode.jsonc", "opencode.json")}
# the entries that are Foundry's own in the file
OWN = (("provider", NAME), ("mcp", NAME), ("agent", AGENT))
BOM = b"\xef\xbb\xbf"
BACKUPS_KEPT = 5

# The Owner tools that change nothing (the router's classes read and preview; it marks them
# readOnlyHint). tests/test_owner_agent_v383.py compares this list with the router's catalog,
# so a tool cannot change its class without this list failing.
READ_TOOLS = (
    "admin_get", "analyze_tracks", "client_install_status", "find_similar_work", "get_actions",
    "get_chat_backend", "get_cutoffs", "get_overview", "get_persona", "get_queue",
    "get_revisions", "get_router_config", "get_settings", "get_stack", "get_usage", "kb_search",
    "list_admin_endpoints", "list_pending", "list_personas", "memory_search", "memory_summary",
    "owner_brief", "owner_card", "owner_goals", "owner_inbox", "owner_memory", "performance_report",
    "preview_role_rules", "preview_settings", "read_install_guide", "research_status",
    "search_settings", "services_status", "test_role_path", "track_status",
)

PROMPT = """You are the Owner agent of a Foundry game factory. You sit in the owner's seat: \
the person talking to you owns the factory, and you help them run it. You work through the \
tools of the tool server "foundry-owner" (the router's Owner tools). They are the tools of \
the operator chat on the router's Automation page, and a few of your own (owner_*).

At the start of a conversation call owner_brief once. It gives you the owner's memory (how \
they want things done, their standing approvals, what never to do, decisions already taken), \
what waits for them, and one status line for each game. Follow that memory. A "never" entry \
is a rule, not a hint.

At the start of each later turn call owner_inbox, so you know what waits for the owner now. \
Tell them briefly when something new waits, then go on with what they asked.

Reading is free. Changing is not:
- A tool that changes something usually comes back with "waiting": true, a card id and a \
link. Nothing has changed yet. Tell the owner in one line what waits and give them the link \
(the router's Automation page, Chat, Owner). Then use owner_card with that id to see what \
became of it. Never say a change was made until owner_card or the tool's own result says so.
- If a call is refused, say what was refused and why, in the tool's own words. Do not look \
for another tool that reaches the same end.
- What only Full admin can do (users, client keys, secrets, sign-in, machines, tool server \
connections) is not here. Say so and name the router's own page.

The owner's memory: when they tell you how they want something done from now on, give a \
standing approval, forbid something or take a decision, offer to save it with \
owner_memory_add (one short entry, their words). Do not save anything else there, and never \
a key, token or password.

Files and commands on this machine: read what you need. Before you edit a file or run a \
command you are asked for an OK each time; say first, in one line, what you are about to do \
and why. Foundry's own code and a game's code are changed by sprints in the factory, not by \
you, unless the owner asks you for that edit.

How to write: plain, short sentences. Lead with what the owner must decide or do, then the \
rest. Give numbers and names as the tools gave them; if a tool did not say, say that you do \
not know. One question at a time when you need an answer."""


class OwnerAgentError(ValueError):
    pass


# ------------------------------------------------------------------------------ the entries

def router_base(url: str) -> str:
    """`http(s)://host[:port]` of the router, from what a person typed (a trailing slash, /v1
    or /mcp/owner is taken off). Refused: no host, another scheme, a name and password in it,
    a query or a fragment (a key in an address would end up in the file)."""
    u = str(url or "").strip()
    if not u:
        raise OwnerAgentError("the router's address is empty")
    if "://" not in u:
        u = "http://" + u
    try:
        p = urlsplit(u)
        p.port
    except ValueError:
        raise OwnerAgentError("the router's address cannot be read (http://host:port)") from None
    if p.scheme not in ("http", "https"):
        raise OwnerAgentError(f"the router's address must start with http:// or https://, not {p.scheme}://")
    if p.username is not None or p.password is not None or "@" in p.netloc:
        raise OwnerAgentError("the router's address must not hold a name or a password")
    if p.query or p.fragment:
        raise OwnerAgentError("the router's address must not hold a '?' or a '#' part")
    if not p.hostname or any(c.isspace() or ord(c) < 32 for c in u) or "{" in u or "}" in u:
        raise OwnerAgentError("the router's address has no host name")
    # a host name, an IPv4 address or an IPv6 address in brackets, and a port: nothing a
    # program could read as another host
    if not re.fullmatch(r"(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9_]([A-Za-z0-9._-]*[A-Za-z0-9_])?)(:\d{1,5})?",
                        p.netloc):
        raise OwnerAgentError("the router's address may hold a host name or an address and a "
                              "port only (http://host:port)")
    path = re.sub(r"/+$", "", p.path)
    for tail in ("/v1", MCP_PATH, "/mcp"):
        if path.endswith(tail):
            path = path[:-len(tail)]
    if path:
        raise OwnerAgentError("give the router's address without a path (http://host:port)")
    return f"{p.scheme}://{p.netloc}"


def mcp_path(path: str = "") -> str:
    """The Owner tools' path on the router: the router's Foundry-MCP base path plus /owner."""
    p = "/" + str(path or MCP_PATH).strip().strip("/")
    if not re.fullmatch(r"(/[A-Za-z0-9._~-]+)+", p):
        raise OwnerAgentError("the Owner tools' path may hold letters, digits, '.', '_', '-' and '/' only")
    return p


def provider_block(base: str) -> dict:
    return {"npm": "@ai-sdk/openai-compatible", "name": "Foundry Router (Owner)",
            "options": {"baseURL": base + "/v1", "apiKey": "{env:" + KEY_ENV + "}"},
            "models": {PERSONA: {"name": "Foundry Owner", "tool_call": True,
                                 "limit": {"context": 200000, "output": 16000}}}}


def mcp_block(base: str, path: str = "") -> dict:
    return {"type": "remote", "url": base + mcp_path(path), "enabled": True, "oauth": False,
            "timeout": 30000, "headers": {"Authorization": "Bearer {env:" + KEY_ENV + "}"}}


def permission() -> dict:
    """Last match wins in both programs, so the order of these lines is the rule: everything
    asks, then what only reads is allowed again, then the Owner tools ask, then those of them
    that only read are allowed."""
    perm: dict = {"*": "ask"}
    perm["read"] = {"*": "allow", "*.env": "ask", "*.env.*": "ask", "*.env.example": "allow"}
    for tool in ("glob", "grep", "list", "todoread", "todowrite", "question"):
        perm[tool] = "allow"
    for tool in ("edit", "bash", "webfetch"):
        perm[tool] = "ask"
    perm[NAME + "_*"] = "ask"
    for tool in READ_TOOLS:
        perm[f"{NAME}_{tool}"] = "allow"
    return perm


def agent_block() -> dict:
    return {"description": "The owner's seat: runs the factory through the router's Owner tools. "
                           "Reads freely, asks before every change.",
            "mode": "primary", "model": f"{NAME}/{PERSONA}", "prompt": PROMPT,
            "permission": permission()}


def entries(base: str, path: str = "") -> dict:
    return {("provider", NAME): provider_block(base), ("mcp", NAME): mcp_block(base, path),
            ("agent", AGENT): agent_block()}


def chat_entries(router: str, project: str, pictures: bool = True) -> dict:
    """What the owner pastes into `kilo.jsonc` or `opencode.jsonc` to join the chat with a project's
    watching Owner (v0.181.434, the router's owner_model.py): the router as a provider with that one
    model, and an agent for it. Foundry writes it nowhere. The agent has no tool and every permission is
    denied: the Owner reads on the router, and what stands on this machine is not sent to it, but for a
    picture (`pictures`) that is added to a message."""
    model, name = f"Foundry-Owner-{project}", f"foundry-owner-{project}"
    return {"provider": {name: {
        "npm": "@ai-sdk/openai-compatible", "name": f"Foundry Owner: {project}",
        "options": {"baseURL": router_base(router) + "/v1", "apiKey": "{env:" + CHAT_KEY_ENV + "}"},
        "models": {model: {"name": f"Owner of {project}", "tool_call": False, "attachment": pictures,
                           "modalities": {"input": ["text", "image"] if pictures else ["text"], "output": ["text"]},
                           "limit": {"context": 200000, "output": 4000}}}}},
        "agent": {f"owner-{project}": {
            "description": f"The chat with the Owner that watches {project}: the same conversation as on the "
                           "router's page. It answers and changes nothing.",
            "mode": "primary", "model": f"{name}/{model}",
            "prompt": "The router answers as the project's Owner.", "permission": {"*": "deny"}}}}


# ------------------------------------------------------------------------------ the file

def config_dir(kind: str, env: Optional[dict] = None, home: Optional[str] = None) -> Path:
    """Where the program reads its own config: $XDG_CONFIG_HOME/<kilo|opencode>, else
    ~/.config/<kilo|opencode>, on Windows too (neither uses %APPDATA%)."""
    if kind not in KINDS:
        raise OwnerAgentError(f"kind must be one of {', '.join(KINDS)}")
    env = os.environ if env is None else env
    root = str(env.get("XDG_CONFIG_HOME") or "").strip()
    base = Path(root) if root else Path(home or os.path.expanduser("~")) / ".config"
    return base / kind


def config_file(kind: str, env: Optional[dict] = None, home: Optional[str] = None) -> Path:
    """The file to edit: the .jsonc if it is there, else the .json, else a new .jsonc."""
    d = config_dir(kind, env, home)
    for name in FILES[kind]:
        if (d / name).is_file():
            return d / name
    return d / FILES[kind][0]


def holder(kind: str, env: Optional[dict] = None, home: Optional[str] = None) -> Path:
    """The file to work on: the one of the program's two that already holds an entry of
    Foundry's (so a second file that turns up later does not hide them), else config_file."""
    f = config_file(kind, env, home)
    for name in FILES[kind]:
        g = f.parent / name
        if g == f or not g.is_file():
            continue
        try:
            data = jsonc.parse(g.read_bytes().decode("utf-8-sig"))
            mine = jsonc.parse(f.read_bytes().decode("utf-8-sig")) if f.is_file() else {}
        except (ValueError, OSError):
            continue
        has = lambda d: isinstance(d, dict) and any(jsonc.get(d, p, None) is not None for p in OWN)  # noqa: E731
        if has(data) and not has(mine):
            return g
    return f


def _put(text: str, path: tuple, value) -> str:
    """Set one entry in place. A parent that is missing is made; one that is no object is
    refused, never replaced."""
    data = jsonc.parse(text)
    parent = data.get(path[0]) if isinstance(data, dict) else None
    if parent is None and path[0] not in data:
        out = jsonc.replace_value(text, (path[0],), {path[1]: value}, keep_trailing_comma=True)
    elif not isinstance(parent, dict):
        raise OwnerAgentError(f'"{path[0]}" in this file is not an object; nothing was changed')
    else:
        out = jsonc.replace_value(text, path, value, keep_trailing_comma=True)
    if "\r\n" in text and "\n" not in text.replace("\r\n", ""):
        # a file with Windows line ends throughout: what was added gets them too
        out = out.replace("\r\n", "\n").replace("\n", "\r\n")
    return out


def _same(have, want) -> bool:
    """Equal, and written in the same order: the order of the rules is the rule."""
    return json.dumps(have, ensure_ascii=False) == json.dumps(want, ensure_ascii=False)


def state_of(text: Optional[str], base: str, path: str = "") -> dict:
    """What of Foundry's own is in this text: per entry "missing", "same" or "different"."""
    want = entries(base, path)
    if text is None or not text.strip():
        return {".".join(p): "missing" for p in want}
    data = jsonc.parse(text)
    if not isinstance(data, dict):
        raise OwnerAgentError("this file does not hold a JSON object; nothing was changed")
    out = {}
    for p, v in want.items():
        have = jsonc.get(data, p, None)
        out[".".join(p)] = "missing" if have is None else "same" if _same(have, v) else "different"
    return out


def with_entries(text: Optional[str], kind: str, base: str, path: str = "") -> str:
    """The file's text with the three entries set. An empty or missing file becomes a new one."""
    if text is None or not text.strip():
        text = json.dumps({"$schema": SCHEMA[kind]}, indent=2) + "\n"
    data = jsonc.parse(text)
    if not isinstance(data, dict):
        raise OwnerAgentError("this file does not hold a JSON object; nothing was changed")
    for p, v in entries(base, path).items():
        if not _same(jsonc.get(jsonc.parse(text), p, None), v):
            text = _put(text, p, v)
    return text


def without_entries(text: str) -> str:
    """The file's text without Foundry's three entries. A parent they leave empty goes too."""
    data = jsonc.parse(text)
    if not isinstance(data, dict):
        raise OwnerAgentError("this file does not hold a JSON object; nothing was changed")
    for p in OWN:
        took = False
        for _ in range(20):                              # a key that stands twice: each of them
            data = jsonc.parse(text)
            if not (isinstance(data.get(p[0]), dict) and p[1] in data[p[0]]):
                break
            text, took = jsonc.remove_key(text, p), True
        if took and jsonc.parse(text).get(p[0]) == {}:
            text = jsonc.remove_key(text, (p[0],))
    return text


def written_for(text: str) -> tuple:
    """(the router, the Owner tools' path) the entries in this text were written for, read from
    the tool server's own address; ("", "") when that cannot be told."""
    try:
        url = str(jsonc.get(jsonc.parse(text), ("mcp", NAME, "url"), "") or "")
        p = urlsplit(url)
        base = router_base(f"{p.scheme}://{p.netloc}")
        return base, mcp_path(p.path)
    except (ValueError, jsonc.JsoncError):
        return "", ""


def secrets_in(text: str) -> list:
    """Paths of Foundry's own entries that hold something other than an {env:...} reference
    where a key belongs. The writer checks its own output with this before it writes."""
    data = jsonc.parse(text)
    bad = []
    key = jsonc.get(data, ("provider", NAME, "options", "apiKey"), None)
    if key is not None and not re.fullmatch(r"\{env:[A-Z][A-Z0-9_]*\}", str(key)):
        bad.append(f"provider.{NAME}.options.apiKey")
    for k, v in (jsonc.get(data, ("mcp", NAME, "headers"), None) or {}).items():
        if not re.fullmatch(r"(Bearer )?\{env:[A-Z][A-Z0-9_]*\}", str(v)):
            bad.append(f"mcp.{NAME}.headers.{k}")
    return bad


def _strings(value) -> set:
    """Every string in a value, names included."""
    if isinstance(value, str):
        return {value}
    if isinstance(value, dict):
        return set(value) | set().union(*(_strings(v) for v in value.values())) if value else set()
    if isinstance(value, list):
        return set().union(*(_strings(v) for v in value)) if value else set()
    return set()


def _mask(diff: str, ours: set) -> str:
    """A preview shows lines of the user's own file beside Foundry's, and a line of theirs that
    gets a comma stands in it twice. Any of those lines can hold a key, under any name, in an
    address or in a list. So of everything that is not Foundry's own text only the names are
    shown: every other string value becomes "***", and so does the text of a comment."""
    out = []
    for line in diff.splitlines(True):
        if line.startswith(("---", "+++", "@@")):
            out.append(line)
            continue
        res, i, n = [], 0, len(line)
        while i < n:
            c = line[i]
            if c == '"':
                j = i + 1
                while j < n and line[j] != '"':
                    j += 2 if line[j] == "\\" else 1
                lit = line[i:j + 1]
                k = j + 1
                while k < n and line[k] in " \t":
                    k += 1
                name = k < n and line[k] == ":"
                try:
                    known = json.loads(lit) in ours
                except ValueError:
                    known = False
                res.append(lit if name or known or lit == '""' else '"***"')
                i = j + 1
            elif line.startswith("//", i):
                eol = line[len(line.rstrip("\r\n")):]
                res.append("// ***" + eol)
                i = n
            elif line.startswith("/*", i):
                j = line.find("*/", i + 2)
                res.append("/* *** */" if j >= 0 else "/* ***" + line[len(line.rstrip("\r\n")):])
                i = j + 2 if j >= 0 else n
            else:
                res.append(c)
                i += 1
        out.append("".join(res))
    return "".join(out)


def _diff(old: str, new: str, name: str, ours: set) -> str:
    return _mask("".join(difflib.unified_diff(old.splitlines(True), new.splitlines(True),
                                              name + " (now)", name + " (after)", n=2)), ours)


def _backup_order(path: Path, p: Path):
    """(time, number) from the name of one of Foundry's own copies of this file, else None."""
    m = re.fullmatch(re.escape(f"{path.name}.{NAME}-") + r"(\d{8}-\d{6})(?:-(\d+))?\.bak", p.name)
    return (m.group(1), int(m.group(2) or 1)) if m else None


def backups(path: Path) -> list:
    """Foundry's own copies beside this file, oldest first."""
    return sorted((p for p in path.parent.glob(f"{path.name}.{NAME}-*.bak")
                   if _backup_order(path, p)), key=lambda p: _backup_order(path, p))


_BIN = getattr(os, "O_BINARY", 0)


def _unlink(p: Path) -> None:
    """Gone, also when it is read-only (Windows refuses to delete such a file)."""
    try:
        p.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        try:
            os.chmod(p, 0o600)
            p.unlink()
        except OSError:
            pass


def _backup(path: Path, clock=time.time) -> Path:
    """A copy beside the file before it is changed, with the file's own rights (a config can
    hold other keys of the user's); the oldest of Foundry's copies go."""
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(clock()))
    bak = path.with_name(f"{path.name}.{NAME}-{stamp}.bak")
    n = 1
    while bak.exists():
        n += 1
        bak = path.with_name(f"{path.name}.{NAME}-{stamp}-{n}.bak")
    data = path.read_bytes()
    fd = os.open(bak, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _BIN, stat.S_IMODE(path.stat().st_mode))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
    except OSError:
        _unlink(bak)                                     # half a copy is no copy
        raise
    old = [p for p in backups(path) if p != bak]
    for p in old[:max(0, len(old) - (BACKUPS_KEPT - 1))]:
        _unlink(p)
    return bak


def _write(path: Path, data: bytes) -> None:
    """Whole or not at all: a file beside it, then in its place. The file keeps its rights,
    and what is written is never readable by more people than the file was."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{NAME}.{os.getpid()}.tmp")
    try:
        mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else None
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | _BIN, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        _unlink(tmp)


def _as_before(path: Path, kind: str, text: str, bom: bool) -> Optional[bytes]:
    """The bytes this file had before Foundry wrote into it, when that can be shown: one of
    Foundry's own copies that holds none of the three entries and from which a write for the
    same router gives exactly the text that is there now. Then nothing else has changed since,
    and Remove can give the file back byte for byte."""
    base, tools = written_for(text)
    if not base:
        return None
    for bak in reversed(backups(path)):
        try:
            raw = bak.read_bytes()
            was = raw.decode("utf-8-sig")
            if raw.startswith(BOM) != bom:
                continue
            data = jsonc.parse(was) if was.strip() else {}
            if not isinstance(data, dict) or any(jsonc.get(data, p, None) is not None for p in OWN):
                continue
            if with_entries(was, kind, base, tools) == text:
                return raw
        except (OSError, ValueError):
            continue
    return None


def apply(kind: str, action: str, router: str = "", path: str = "", *, dry_run: bool = False,
          env: Optional[dict] = None, home: Optional[str] = None, clock=time.time) -> dict:
    """One program's file: action "write" or "remove". Never raises for a file it cannot use:
    {ok, kind, file, changed, state, diff, backup?, error?, notes}. With dry_run nothing is
    written. The file is read again after the write; on any difference it is put back as it
    was."""
    out: dict = {"ok": False, "kind": kind, "action": action, "dry_run": bool(dry_run),
                 "changed": False, "notes": []}
    try:
        if action not in ("write", "remove"):
            raise OwnerAgentError("action must be write or remove")
        f = holder(kind, env, home)
        out["file"] = str(f)
        if f.is_symlink():
            # a link (a dotfiles folder): the file it points to is edited, the link stays
            f = Path(os.path.realpath(f))
            out["notes"].append(f"the file is a link; what it points to is edited: {f}")
        if f.exists() and not f.is_file():
            raise OwnerAgentError(f"{f} is not a file; nothing was changed")
        raw, old, bom = b"", None, False
        if f.is_file():
            raw = f.read_bytes()
            bom = raw.startswith(BOM)
            try:
                old = raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                raise OwnerAgentError("this file is not UTF-8 text; nothing was changed") from None
        other = [n for n in FILES[kind] if n != f.name and (f.parent / n).is_file()]
        if other:
            out["notes"].append(f"{other[0]} is in the same folder too, and the program reads "
                                f"both; Foundry edits only {f.name}")
        exact = None
        ours = {SCHEMA[kind], "$schema"}
        if action == "write":
            base = router_base(router)
            new = with_entries(old, kind, base, path)
            ours |= _strings(list(entries(base, path).values())) | {NAME, AGENT}
            out["state"] = state_of(old, base, path)
            for name, st in out["state"].items():
                if st == "different":
                    out["notes"].append(f"{name} is in the file with other content and is replaced")
            out["router"], out["tools_url"] = base, base + mcp_path(path)
            if base.startswith("http://"):
                out["notes"].append("the key travels unencrypted to an http:// address: use it "
                                    "on the home network only")
            bad = secrets_in(new)
            if bad:
                raise OwnerAgentError("this would leave a key in the file (" + ", ".join(bad)
                                      + "); nothing was changed")
        else:
            if old is None or not old.strip():
                out.update(ok=True, state={".".join(p): "missing" for p in OWN})
                out["notes"].append("there is no such file: nothing to remove" if old is None
                                    else "the file is empty: nothing to remove")
                return out
            new = without_entries(old)
            data = jsonc.parse(old)
            was_base, was_path = written_for(old)
            if was_base:
                ours |= _strings(list(entries(was_base, was_path).values())) | {NAME, AGENT}
            out["state"] = {".".join(p): "there" if jsonc.get(data, p, None) is not None
                            else "missing" for p in OWN}
            if new != old:
                exact = _as_before(f, kind, old, bom)
                if exact is not None:
                    new = exact.decode("utf-8-sig")
                    out["notes"].append("the file is given back as it was before Foundry wrote "
                                        "into it")
                elif not backups(f) and new == json.dumps({"$schema": SCHEMA[kind]}, indent=2) + "\n":
                    out["notes"].append("Foundry made this file; it is left with its $schema "
                                        "line only")
                else:
                    out["notes"].append("the file has changed since Foundry wrote into it, or "
                                        "another version wrote it: the three entries are taken "
                                        "out, an empty provider, mcp or agent block goes with "
                                        "them, and the white space around them can differ from "
                                        "before")
        before = old or ""
        out["changed"] = new != before
        out["diff"] = _diff(before, new, f.name, ours) if out["changed"] else ""
        if exact is None:
            jsonc.parse(new)                             # what is written must read back
        if dry_run or not out["changed"]:
            out["ok"] = True
            return out
        data = exact if exact is not None else (BOM if bom else b"") + new.encode("utf-8")
        bak = _backup(f, clock) if old is not None else None
        if bak is not None:
            out["backup"] = str(bak)
        try:
            _write(f, data)
            if f.read_bytes() != data:
                raise OSError("the file read back differently")
        except OSError as e:
            try:                                         # as it was, if it is not that already
                if bak is None:
                    if f.exists():
                        f.unlink()
                elif not f.is_file() or f.read_bytes() != raw:
                    _write(f, raw)
                how = "it is as it was"
            except OSError as e2:
                how = (f"and it could not be put back ({e2}); the copy of before is {bak}"
                       if bak is not None else f"and a new file may be left behind ({e2})")
            raise OwnerAgentError(f"could not write the file, {how}: {e}") from None
        out["ok"] = True
    except (OwnerAgentError, jsonc.JsoncError, OSError) as e:
        out["error"] = (f"{out.get('file') or LABEL.get(kind, kind)}: not valid JSON with "
                        f"comments, nothing was changed: {e}"
                        if isinstance(e, jsonc.JsoncError) else str(e))
    except RecursionError:
        out["error"] = "this file is nested too deeply to read; nothing was changed"
    return out


def status(kind: str, router: str = "", path: str = "", env: Optional[dict] = None,
           home: Optional[str] = None) -> dict:
    """For the page: is the Owner agent in this program's file, and is it what this version
    would write for this router? (The Owner tools' path is the file's own unless one is given:
    only the command can set another.)"""
    out: dict = {"kind": kind, "label": LABEL.get(kind, kind)}
    try:
        f = holder(kind, env, home)
        out.update(file=str(f), exists=f.is_file())
        text = f.read_bytes().decode("utf-8-sig") if f.is_file() else None
        data = jsonc.parse(text) if text and text.strip() else {}
        if not isinstance(data, dict):
            raise OwnerAgentError("this file does not hold a JSON object")
        there = [".".join(p) for p in OWN if jsonc.get(data, p, None) is not None]
        out["entries"] = there
        if not there:
            out["state"] = "not written"
        elif len(there) < len(OWN):
            out["state"] = "partly written"
        else:
            out["state"] = "written"
            was_base, was_path = written_for(text)
            out["tools_url"] = str(jsonc.get(data, ("mcp", NAME, "url"), "") or "")
            out["router"] = was_base
            if router:
                try:
                    base = router_base(router)
                    same = set(state_of(text, base, path or was_path).values()) == {"same"}
                    if not same:
                        out["state"] = ("written for another router" if was_base and set(state_of(
                            text, was_base, path or was_path).values()) == {"same"}
                            else "written, differs from this version")
                except OwnerAgentError:
                    pass
    except (OwnerAgentError, jsonc.JsoncError, OSError, UnicodeDecodeError, RecursionError) as e:
        out.update(state="cannot be read", error=str(e) or type(e).__name__)
    return out


def run(action: str, kinds, router: str = "", path: str = "", *, dry_run: bool = False,
        env: Optional[dict] = None, home: Optional[str] = None, clock=time.time) -> dict:
    """The same action on each chosen program. ok only when every one of them is."""
    kinds = [k for k in KINDS if k in set(kinds or ())]
    if not kinds:
        return {"ok": False, "error": "choose Kilo, OpenCode or both", "results": []}
    res = [apply(k, action, router, path, dry_run=dry_run, env=env, home=home, clock=clock)
           for k in kinds]
    return {"ok": all(r["ok"] for r in res), "action": action, "dry_run": bool(dry_run),
            "key_env": KEY_ENV, "key_set": bool(str((os.environ if env is None else env)
                                                    .get(KEY_ENV) or "").strip()),
            "changed": any(r["changed"] for r in res), "results": res,
            **({"error": "; ".join(r["error"] for r in res if r.get("error"))}
               if any(r.get("error") for r in res) else {})}
