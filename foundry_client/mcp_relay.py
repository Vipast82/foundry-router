"""Studio MCP relay (D58, v0.181.344): the Studio MCP servers of a Windows slot run inside
the Foundry Client, in the signed-in Windows session that runs Studio, and reach the
coordinator's gate and the sessions' Kilo through this relay.

Why: on a Windows slot the coordinator's commands arrive over ssh, as the admin account
(upkeep only, D59), in a session with no desktop. Studio runs in another account's desktop
session. An MCP server started over ssh is not known to reach that Studio (D58: no probe;
build the relay). So the client, which runs in Studio's session, starts the server there
and passes its stdin and stdout through a loopback socket.

  listener   RelayServer: 127.0.0.1 only, on studio.mcp_relay_port (0 = a free port).
             At each start it writes {v, port, token, pid} to the relay file
             (studio.mcp_relay_file; empty = default_file(): on Windows
             C:/Foundry/studio-slot/relay/mcp-relay.json, the slot layout; elsewhere
             ~/.config/foundry-client/mcp-relay.json). It is written in a folder of the
             client's own that is made private first (Windows: only the account running the
             client, administrators and SYSTEM, no inherited permissions; Linux: mode 700),
             so no one else can open it before the token is in it; the file gets the same
             permissions itself, then replaces the relay file. A file that cannot be made
             private is never written and the relay does not start.
  connector  python -m foundry_client.mcp_relay connect official|community [--file F]
             (the standard library and foundry_platform only; the slot's bin wrappers studio-mcp-official and
             robloxstudio-mcp run it). It reads the relay file, sends one JSON line
             {"v": 1, "token": ..., "server": ...}, waits for {"ok": true}, then passes
             bytes both ways until either side ends.

  reopen     python -m foundry_client.mcp_relay reopen [--slot-env F] [--task T] (v0.181.345,
             D49 W2): the slot's studio-reopen. One line {"v": 1, "token": ..., "op":
             "reopen", "place_id", "universe_id", "never", "task"}; the client reopens Studio
             (studio.py, forced: Studio is ended when it asks to save) and answers one line
             when the reopen has ended. v0.181.354 (D62, B-06): the place, universe and
             never-open list are the Studio client's own settings (account-setup writes them
             from the reseed's pull); the request still sends the place of the lanes
             account's slot.env, and a place or universe other than the client's is refused
             (counted with the refused calls). No place in the settings: refused.
  ping       python -m foundry_client.mcp_relay ping (v0.181.346, D49 W3): the client answers
             with its release (a client older than this one answers "unknown request", which
             still shows the relay runs). The Windows slot's foundry-slot doctor asks it.
  luau       python -m foundry_client.mcp_relay luau --code C [--server community] (v0.181.346):
             one Studio MCP session through the relay that runs execute_luau and prints the
             answer's text (the doctor's place, HTTP and account check, as mcp-smoke.js does in
             a Linux slot's container).

The caller names only which server: the commands are fixed here (Studio's own mcp.bat of
the client's account, and the pinned robloxstudio-mcp), never taken from the caller. When
the caller's side closes, the server gets end of input and a few seconds to exit, then its
whole process tree is ended (on Windows a job object holds the tree, so a server's children
also end when the client itself exits or is killed). A server that exits closes the socket.
Off by default (studio.mcp_relay); a relay that cannot start is tried again every 30 s
while the setting is on.
"""
from __future__ import annotations

import hmac
import json
import os
import secrets as _rnd
import select
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Optional

import foundry_platform as _plat        # standard library only, beside this package
from foundry_platform import keys as KEYS

PROTOCOL = 1
KINDS = ("official", "community")
# = foundry_coordinator.mcp_stdio.COMMUNITY_PACKAGE and install/pins.env MCP_VERSION
# (tests/test_pins_agree_v303.py); the client never imports the coordinator's MCP client
COMMUNITY_PACKAGE = "@chrrxs/robloxstudio-mcp@3.6.0"
NPX = r"C:\Program Files\nodejs\npx.cmd"
HANDSHAKE_MAX = 4096          # bytes of the first line
# v0.181.354 (D62, B-15): any local account may connect before the token is checked, so a
# first line has 2 s (was 10; the connector sends it at once) and 64 connections may be sending
# theirs (was 16). A gate needs at most MAX_SESSIONS + MAX_OPS + a ping at once, each a line
# within milliseconds; a waiting one costs a thread and a 4 KiB buffer. Holding all 64 now takes
# 64 connections renewed every 2 s, not 16 every 10 s (narrowed, not closed: loopback has no
# per-caller limit).
HANDSHAKE_S = 2.0             # the whole first line, not each read (the relay's side)
MAX_HANDSHAKES = 64           # connections still sending their first line
ASK_S = 10.0                  # the connector's own connect and answer waits (unchanged)
MAX_SESSIONS = 8
GRACE_S = 5.0                 # a server's time to exit after its end of input
RETRY_S = 30.0
# v0.181.345 (D49 W2): requests other than a server session (the slot's studio-reopen)
OPS = ("reopen", "ping")      # ping: v0.181.346 (the slot doctor's relay check)
MAX_OPS = 2                   # requests running at once
REOPEN_WAIT_S = 1500          # a Studio update (15 min), the close, the open and its settle
STDERR_KEEP = 2000            # the tail of a server's stderr kept for the client's events
# the slot layout's relay file (the connector's and the client's default on Windows)
SLOT_FILE = "C:/Foundry/studio-slot/relay/mcp-relay.json"

# v0.181.352 (D64, Victor 2026-12-17: "One list for the account"): the Studio MCP tools a relay
# session may call. The lanes account runs both the lanes' agents and the gate's pipeline (D60),
# so the relay cannot tell them apart: it enforces ONE list for every session, the gate's tools
# and the lanes' (TOOLS). A tools/call naming any other tool is answered here as an error and
# never reaches the server; a tools/list answer shows only the listed tools (fewer tool
# definitions in every agent's context). A lane session (the agents' Kilo, `connect --profile
# lane`) asks for the tighter LANE_TOOLS, without the official server's copies of community
# tools: that cuts context only, it is NOT a security line (anything on the lanes account can
# connect without the profile). Each tool's reason:
#   execute_luau            Luau in the edit DataModel / a playtest's server (the gate's checks
#                           and push, the slot doctor; lanes). Official copy: the gate only.
#   solo_playtest           start / stop / status of a playtest (gate, lanes)
#   multiplayer_playtest    the gate's multi-player rows; lanes' multi-player checks
#   eval_server_runtime     Luau in a running playtest's server (gate, lanes)
#   eval_client_runtime     Luau in a running playtest's client (gate, lanes)
#   get_runtime_logs        a playtest's output (gate, lanes)
#   capture_screenshot      the viewport (gate screenshots, lanes' visual checks)
#   get_connected_instances which Studio a call goes to (robloxstudio-mcp routes by it)
#   get_request_status      the answer of a long call that came back pending
#   set_device_simulator    device sizes (the gate's device rows, lanes' UI checks)
#   get_studio_state        edit / play state (official server; gate, lanes)
#   get_console_output      Studio's output window (official server; gate, lanes)
#   list_roblox_studios     which Studio a call goes to (the official server needs studio_id)
#   start_stop_play         a fresh Server VM for a service check (AGENT_RULES.md; lanes)
# Not listed, so refused: everything that reaches Roblox with the owner's sign-in or keys AS A
# TOOL (open_cloud_invoke, upload_asset, upload_image, manage_experience, manage_monetization,
# save_place, http_get, insert_asset, generate_*), script edits in Studio that Rojo would not
# keep, rbxm import / export and recordings (they take file paths), user input simulation.
# execute_luau and the runtime evals stay: Luau can still do in Studio what a plugin's Luau can.
# A code constant, not a setting (as slot_pool.WINDOWS_USER_MOVES on the router).
TOOLS = {
    "community": ("execute_luau", "solo_playtest", "multiplayer_playtest", "eval_server_runtime",
                  "eval_client_runtime", "get_runtime_logs", "capture_screenshot",
                  "get_connected_instances", "get_request_status", "set_device_simulator"),
    "official": ("execute_luau", "get_studio_state", "get_console_output", "list_roblox_studios",
                 "start_stop_play"),
}
LANE_TOOLS = {
    "community": TOOLS["community"],
    # the community server's execute_luau does what the official copy does
    "official": tuple(t for t in TOOLS["official"] if t != "execute_luau"),
}
PROFILES = {"lane": LANE_TOOLS}
# the JSON-RPC methods a caller may send (and notifications/*, and answers to the server's own
# requests); the listing methods for resources and prompts are answered here with empty lists
# (the initialize answer offers neither); anything else is answered "method not allowed"
METHODS = ("initialize", "ping", "tools/list", "tools/call", "logging/setLevel")
EMPTY_LISTS = {"resources/list": {"resources": []},
               "resources/templates/list": {"resourceTemplates": []},
               "prompts/list": {"prompts": []}}
MAX_ID = 2 ** 53                      # a JSON-RPC id: a string or an integer a JS number keeps
# an argument naming a file or folder (also nested, e.g. import_rbxm's source.path, and every
# string below such a key): only a drive path inside the slot's game copy
# (C:/Foundry/studio-slot/work/<SLOT_GAME> from the slot's slot.env, which only administrators
# write), checked as text before anything touches the disk, then with no link on the way. No
# listed tool takes one today: this keeps a later change to the lists from opening the disk.
# (The Studio account, which runs the servers, cannot read the game copies either: D61's deny,
# so a path tool would also need a folder that account may write.)
PATH_KEY_RE = r"(?i)(path|paths|file|files|filename|dir|directory|folder|url|uri)$"
# ... except the keys that name places in Studio's DataModel (instance_paths, parent_path ...)
DATAMODEL_KEY_RE = r"(?i)^(instance|parent|script|canonical|datamodel)_?paths?$"
SLOT_ROOT = "C:/Foundry/studio-slot"
MAX_UP_LINE = 64 * 1024 * 1024        # one JSON-RPC message from the caller (the gate's push)
MAX_DOWN_LINE = 96 * 1024 * 1024      # one from the server (screenshots come base64)
NOTES_PER_SESSION = 5                 # refusals noted in the client's log; all are counted
# a refused name as it is counted and shown (the caller chooses it: only tool-shaped names reach
# the coordinator's board and the Lead's view)
NAME_RE = r"[a-z][a-z0-9_]{0,63}|method:[a-z][a-z/]{0,59}|batch"


def _is_windows() -> bool:
    return _plat.is_windows()


def _system32(exe: str) -> str:
    return os.path.join(os.environ.get("SystemRoot") or r"C:\Windows", "System32", exe)


def server_argv(kind: str) -> list:
    """The command of one of the two Studio MCP servers, as the account running this client
    starts it (the same shapes as foundry_coordinator.mcp_stdio's defaults)."""
    if kind == "official":
        if not _is_windows():
            raise ValueError("the official Studio MCP server runs only on Windows")
        lad = os.environ.get("LOCALAPPDATA") or ""
        if not os.path.isabs(lad):
            raise ValueError("LOCALAPPDATA is not set for the account running the client")
        return [_system32("cmd.exe"), "/d", "/c", os.path.join(lad, "Roblox", "mcp.bat")]
    if kind == "community":
        import shutil
        if _is_windows():                       # npx.cmd is a batch file: it needs cmd.exe
            return [_system32("cmd.exe"), "/d", "/c",
                    shutil.which("npx.cmd") or shutil.which("npx") or NPX, "-y", COMMUNITY_PACKAGE]
        return [shutil.which("npx") or "npx", "-y", COMMUNITY_PACKAGE]
    raise ValueError(f"unknown MCP server {kind!r} (known: {', '.join(KINDS)})")


def default_file() -> Path:
    """The same on both sides (the connector needs nothing beyond the standard library)."""
    if _is_windows():
        return Path(SLOT_FILE)
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "foundry-client" / "mcp-relay.json"


def relay_file(st: dict) -> Path:
    f = str((st or {}).get("mcp_relay_file") or "").strip()
    return Path(os.path.expandvars(os.path.expanduser(f))) if f else default_file()


# ------------------------------------------------------------------ Windows pieces
def _own_sid() -> str:
    try:
        out = subprocess.run([_system32("whoami.exe"), "/user", "/fo", "csv", "/nh"],
                             capture_output=True, timeout=20,
                             creationflags=_plat.no_window_flags()).stdout
        # the name is in the console's code page; only the (ASCII) SID is read
        sid = out.decode("ascii", "replace").strip().rsplit(",", 1)[-1].strip().strip('"')
        return sid if sid.startswith("S-1-") else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


SID_RE = r"S-1-5-21-\d{1,10}-\d{1,10}-\d{1,10}-\d{1,10}"     # a local or domain account


def lock_file(path: Path, reader: str = "") -> str:
    """Windows: the file or folder keeps no inherited permission; only this account,
    administrators and SYSTEM may use it (a folder: and what is made in it). v0.181.345:
    `reader` (an account's SID, studio.mcp_relay_reader) may read it too: the slot's upkeep
    account, whose lanes' Kilo runs without administrator rights. '' when done, else why not."""
    import re
    sid = _own_sid()
    if not sid:
        return "the account running the client could not be read (whoami /user)"
    if reader and not re.fullmatch(SID_RE, reader):
        return f"studio.mcp_relay_reader {reader!r} is not an account SID"
    inh = "(OI)(CI)" if Path(path).is_dir() else ""
    try:
        r = subprocess.run([_system32("icacls.exe"), str(path), "/inheritance:r", "/grant:r",
                            f"*{sid}:{inh}F", f"*S-1-5-32-544:{inh}F", f"*S-1-5-18:{inh}F"]
                           + ([f"*{reader}:{inh}R"] if reader else []),
                           capture_output=True, timeout=30,
                           creationflags=_plat.no_window_flags())
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"icacls did not run ({e})"
    out = (r.stdout + r.stderr).decode("utf-8", "replace").strip()
    return "" if r.returncode == 0 else f"icacls failed: {out[:200]}"


def _job():
    """Windows: a job object that ends every process in it when its handle closes."""
    if not _is_windows():
        return None
    try:
        from foundry_coordinator import procjob
        return procjob._win_job()
    except Exception:                                             # noqa: BLE001
        return None


_jobs = threading.Lock()


def _kill(p: subprocess.Popen, job, once: list) -> None:
    """End the server's whole tree, once per session (`once`, shared by every caller, so a
    later call never signals a process group whose id was given out again): its job
    (Windows; children too, even after cmd.exe has exited), else taskkill /T, else its
    process group (POSIX)."""
    with _jobs:
        first, once[0] = not once[0], True
    if first:
        _end_tree(p, job)
    try:
        p.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


def _end_tree(p: subprocess.Popen, job) -> None:
    if job is not None:
        try:
            from foundry_coordinator import procjob
            procjob._win_close(job, kill=True)
        except Exception:                                         # noqa: BLE001
            pass
    if not _is_windows():
        try:                                    # the group, even when its leader has exited
            import signal
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
    if p.poll() is None:
        if _is_windows() and job is None:
            try:
                subprocess.run([_system32("taskkill.exe"), "/T", "/F", "/PID", str(p.pid)],
                               capture_output=True, timeout=15,
                               creationflags=_plat.no_window_flags())
            except (OSError, subprocess.TimeoutExpired):
                pass
        try:
            p.kill()
        except OSError:
            pass


def _read_line(conn: socket.socket, limit: int, deadline: float) -> tuple:
    """(the first line, the bytes after it). The deadline is for the whole line."""
    buf = b""
    while b"\n" not in buf:
        left = deadline - time.monotonic()
        if left <= 0:
            raise ValueError("the first line took too long")
        conn.settimeout(left)
        chunk = conn.recv(256)
        if not chunk:
            break
        buf += chunk
        if len(buf) > limit and b"\n" not in buf[:limit]:
            raise ValueError("the first line is too long")
    i = buf.find(b"\n")
    return (buf, b"") if i < 0 else (buf[:i], buf[i + 1:])


def allowed_tools(kind: str, profile: str = "", tools: Optional[dict] = None) -> frozenset:
    """v0.181.352 (D64): the tools a session on `kind` may call: the account's list, narrowed to
    the profile's for a profile ("lane"). Raises ValueError for an unknown profile."""
    base = frozenset((tools if tools is not None else TOOLS).get(kind) or ())
    if not profile:
        return base
    if profile not in PROFILES:
        raise ValueError(f"unknown profile {profile!r} (known: {', '.join(sorted(PROFILES))})")
    return base & frozenset(PROFILES[profile].get(kind) or ())


def game_dir_from(slot_env: str) -> str:
    """The slot's game copy, <slot root>/work/<SLOT_GAME>, from the slot's slot.env ('' when
    it names none or a name that is not one)."""
    import re
    try:
        text = Path(slot_env).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return ""
    game = ""
    for line in text.splitlines():
        m = re.match(r"\s*SLOT_GAME=['\"]?([^'\"]*)['\"]?\s*$", line)
        if m:
            game = m.group(1).strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", game):
        return ""
    return str(Path(slot_env).parent / "work" / game)


def _path_args(obj, key: str = "", depth: int = 0, under: bool = False):
    """(key, value) of every argument whose key names a file or folder, nested included; below
    such a key every value counts (an object in a list of files too)."""
    import re
    if depth > 8:
        yield key or "?", obj               # too deep to read: counted as a path
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            filey = under or (isinstance(k, str) and bool(re.search(PATH_KEY_RE, k))
                              and not re.search(DATAMODEL_KEY_RE, k))
            yield from _path_args(v, str(k), depth + 1, filey)
    elif isinstance(obj, list):
        for v in obj:
            yield from _path_args(v, key, depth + 1, under)
    elif under:
        yield key or "?", obj


def _drive_path(p) -> str:
    """`p` as 'c:/a/b' when it is a plain absolute path on a drive ('' otherwise): no UNC or
    device path, no stream (a ':' past the drive), no '.' or '..' part, no part ending in a dot
    or a space, no '~' (a short name), no control character. Text only: the disk is not read."""
    import re
    if not isinstance(p, str) or not p or len(p) > 1024:
        return ""
    if not re.match(r"[A-Za-z]:[\\/]", p) or re.search(r"[\x00-\x1f~*?\"<>|]", p) \
            or ":" in p[2:]:
        return ""
    parts = [x for x in re.split(r"[\\/]+", p[3:]) if x]
    if any(x in (".", "..") or x[-1] in ". " for x in parts):
        return ""
    return (p[0].lower() + ":/" + "/".join(parts)).rstrip("/")


def _not_a_link(path: str) -> bool:
    """`path` exists as itself, not a link or junction (read without following it), or does not
    exist; False when it cannot be read."""
    import stat
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return True
    except (OSError, ValueError):
        return False
    return not (stat.S_ISLNK(st.st_mode) or getattr(st, "st_file_attributes", 0) & 0x400)


def _inside(path, root: str) -> bool:
    """`path` is a drive path inside `root`, as text first (the root's part ASCII, compared
    without case); then the root and every part below it, read one at a time without following
    any, is no link or junction (so the disk is never read through a link the lanes account
    made, nor a share opened)."""
    p, r = _drive_path(path), _drive_path(root)
    if not p or not r or not p[:len(r)].isascii() \
            or not p.lower().startswith(r.lower() + "/"):
        return False
    cur = r
    if not _not_a_link(cur):
        return False
    for part in p[len(r) + 1:].split("/"):
        cur = cur + "/" + part
        if not _not_a_link(cur):
            return False
        if not os.path.lexists(cur):
            return True                     # nothing below it exists yet
    return True


def call_refusal(name, args, allowed: frozenset, game_dir: Callable[[], str]) -> str:
    """Why a tools/call is refused ('' = it may go to the server)."""
    if not isinstance(name, str) or name not in allowed:
        return (f"the Studio MCP tool {str(name)[:80]!r} is not allowed on this slot (D64: "
                f"the relay lets through only {', '.join(sorted(allowed)) or 'no tool'})")
    if args is None:
        return ""
    if not isinstance(args, dict):
        return "the tool's arguments are not a JSON object"
    paths = list(_path_args(args))
    if paths:
        root = game_dir() or ""
        for k, v in paths:
            if not _inside(v, root):
                return (f"{name}: the argument {str(k)[:40]} names a file outside the slot's game "
                        "copy (D64: file paths only inside it)")
    return ""


class _Refused(ValueError):
    """A message the relay does not pass (its reason)."""


def _strict_load(text: str):
    """json.loads that refuses duplicate keys at any level and NaN / Infinity (the servers'
    parsers may read either another way). Raises ValueError (also for nesting too deep)."""
    def pairs(items):
        d = {}
        for k, v in items:
            if k in d:
                raise ValueError(f"duplicate key {k[:40]!r}")
            d[k] = v
        return d

    def const(name):
        raise ValueError(f"{name} is not JSON")

    def num(x):
        v = float(x)
        if v != v or v in (float("inf"), float("-inf")):
            raise ValueError(f"{x[:20]} is out of range")
        return v
    try:
        return json.loads(text, object_pairs_hook=pairs, parse_constant=const, parse_float=num)
    except RecursionError:
        raise ValueError("nested too deep") from None


def _dump(m) -> bytes:
    return (json.dumps(m, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")


class _Filter:
    """v0.181.352 (D64): one session's JSON-RPC lines, read both ways (MCP over stdio: one
    message a line). Caller -> server: only the methods in METHODS (and notifications, and
    answers to the server's requests), re-written from what was parsed, never the raw line; a
    tools/call of a tool not allowed (or with a path outside the game copy) is answered here and
    never forwarded; a batch (MCP has none since 2025-06-18) is refused whole; a line that is not
    strict JSON is dropped. Server -> caller: the answer to a tools/list shows only the allowed
    tools, and the initialize answer offers only tools and logging and names the list."""

    def __init__(self, kind: str, allowed: frozenset, game_dir: Callable[[], str],
                 note: Callable[[str], None], count: Callable[[str], None] = lambda n: None):
        self.kind, self.allowed, self.game_dir = kind, allowed, game_dir
        self._note, self.count = note, count
        self.lists: set = set()             # ids of tools/list requests not answered yet
        self.inits: set = set()             # ids of initialize requests not answered yet
        self.lock = threading.Lock()
        self.noted: set = set()

    def note(self, what: str, key: str) -> None:
        """At most NOTES_PER_SESSION notes a session, one per tool or kind of line."""
        if key in self.noted or len(self.noted) >= NOTES_PER_SESSION:
            return
        self.noted.add(key)
        self._note(f"Studio MCP relay: {what} on the {self.kind} server"
                   + (" (further refusals in this session are counted, not logged)"
                      if len(self.noted) == NOTES_PER_SESSION else ""))

    @staticmethod
    def _id(v) -> str:
        if isinstance(v, float) and v.is_integer():
            v = int(v)
        return json.dumps(v, sort_keys=True)

    @staticmethod
    def _good_id(m: dict) -> bool:
        if "id" not in m:
            return True
        v = m["id"]
        return (isinstance(v, str) and len(v) <= 200) or \
            (type(v) is int and -MAX_ID < v < MAX_ID)

    def _error(self, mid, text: str) -> bytes:
        return _dump({"jsonrpc": "2.0", "id": mid, "result": {
            "content": [{"type": "text", "text": text}], "isError": True}})

    def _refuse(self, name: str, mid, why: str, has_id: bool):
        self.count(name)
        self.note(f"refused {name[:80]!r}", "tool:" + name[:80])
        return None, (self._error(mid, why) if has_id else None)

    def up(self, line: bytes):
        """(bytes to forward or None, bytes to answer the caller or None)."""
        if not line.strip():
            return None, None
        try:
            m = _strict_load(line.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as e:
            self.count("")
            self.note(f"dropped a line that is not strict JSON ({str(e)[:60]})", "json")
            return None, None
        if isinstance(m, list):
            out = []
            for x in m:
                if isinstance(x, dict) and "id" in x and self._good_id(x):
                    out.append(self._refuse("batch", x.get("id"),
                                            "batches are not taken by this relay", True)[1])
            if not out:
                self.count("")
            self.note("refused a batch", "batch")
            return None, b"".join(out) or None
        if not isinstance(m, dict) or not self._good_id(m):
            self.count("")
            self.note("dropped a message with no usable id", "id")
            return None, None
        has_id, mid = "id" in m, m.get("id")
        method = m.get("method")
        if method is None:
            # an answer to one of the server's own requests (roots, sampling ...)
            if has_id and ("result" in m or "error" in m):
                return _dump(m), None
            self.count("")
            self.note("dropped a message with no method", "nomethod")
            return None, None
        if not isinstance(method, str):
            self.count("")
            return None, None
        if method in EMPTY_LISTS:
            return None, (_dump({"jsonrpc": "2.0", "id": mid, "result": EMPTY_LISTS[method]})
                          if has_id else None)
        if method.startswith("notifications/"):
            return _dump(m), None
        if method not in METHODS:
            self.count("method:" + method[:60])
            self.note(f"refused the method {method[:60]!r}", "method:" + method[:60])
            return None, (_dump({"jsonrpc": "2.0", "id": mid, "error": {
                "code": -32601, "message": f"method {method[:60]!r} is not allowed by the "
                                           "Studio MCP relay on this slot (D64)"}})
                          if has_id else None)
        if method == "tools/call":
            params = m.get("params") if isinstance(m.get("params"), dict) else {}
            why = call_refusal(params.get("name"), params.get("arguments"), self.allowed,
                               self.game_dir)
            if why:
                return self._refuse(str(params.get("name")), mid, why, has_id)
        elif method in ("tools/list", "initialize") and has_id:
            key = self._id(mid)
            with self.lock:
                dup = key in self.lists or key in self.inits
                if not dup:
                    (self.lists if method == "tools/list" else self.inits).add(key)
            if dup:
                self.count("")
                return None, _dump({"jsonrpc": "2.0", "id": mid, "error": {
                    "code": -32600, "message": "this id is still waiting for its answer"}})
        return _dump(m), None

    def down(self, line: bytes) -> bytes:
        with self.lock:
            if not self.lists and not self.inits:
                return line
        try:
            m = json.loads(line.decode("utf-8"))
        except (ValueError, UnicodeDecodeError, RecursionError):
            return line
        if not isinstance(m, dict) or "id" not in m or "method" in m:
            return line
        key = self._id(m.get("id"))
        with self.lock:
            if key in self.lists:
                self.lists.discard(key)
                kind = "list"
            elif key in self.inits:
                self.inits.discard(key)
                kind = "init"
            else:
                return line
        res = m.get("result")
        if not isinstance(res, dict):
            return line
        if kind == "list" and isinstance(res.get("tools"), list):
            res["tools"] = [t for t in res["tools"]
                            if isinstance(t, dict) and t.get("name") in self.allowed]
        elif kind == "init":
            caps = res.get("capabilities")
            if isinstance(caps, dict):
                res["capabilities"] = {k: v for k, v in caps.items() if k in ("tools", "logging")}
            text = res.get("instructions") if isinstance(res.get("instructions"), str) else ""
            res["instructions"] = (text + ("\n\n" if text else "") + "On this slot the Studio MCP "
                                   "relay lets through only these tools: "
                                   + ", ".join(sorted(self.allowed)) + ". Any other tool, "
                                   "including one named above, is refused (D64): treat a "
                                   "refusal as a tooling stop, do not retry it.")
        return json.dumps(m).encode("utf-8") + b"\n"


class _TooLong(ValueError):
    pass


def _lines(read: Callable[[], bytes], limit: int):
    """Complete lines (with their newline) from a byte stream; a last line without one at the
    end. Raises ValueError for a line longer than `limit`."""
    buf = bytearray()
    scanned = 0                             # bytes of buf already known to hold no newline
    while True:
        b = read()
        if not b:
            break
        buf.extend(b)
        while True:
            i = buf.find(b"\n", scanned)
            if i < 0:
                scanned = len(buf)
                break
            yield bytes(buf[:i + 1])
            del buf[:i + 1]
            scanned = 0
        if len(buf) > limit:
            raise _TooLong(f"a message longer than {limit} bytes")
    if buf:
        yield bytes(buf)


class RelayServer:
    """The client's side. `commands` replaces the two servers' commands (tests only).
    v0.181.352 (D64): `tools` the tool lists it enforces (TOOLS; None lets every tool through:
    tests only), `game_dir` where file arguments may point (default: the slot's game copy)."""

    def __init__(self, file: Path, port: int = 0, commands: Optional[dict] = None,
                 log: Callable[[str], None] = print, max_sessions: int = MAX_SESSIONS,
                 locker: Optional[Callable[..., str]] = None,
                 ops: Optional[dict] = None, reader: str = "",
                 tools: Optional[dict] = TOOLS, game_dir: Optional[Callable[[], str]] = None):
        self.file = Path(file)
        self.tools = tools
        self.game_dir = game_dir or (lambda: game_dir_from(os.path.join(SLOT_ROOT, "slot.env")))
        self.tools_refused = 0
        self.refused_tools: list = []       # the last refused tool names, newest last
        self.port_wanted = int(port or 0)
        self.commands = commands
        self.log = log
        self.max_sessions = max_sessions
        self.locker = locker or (lock_file if _is_windows() else (lambda p: ""))
        self.token = ""
        self.port = 0
        self.sock: Optional[socket.socket] = None
        self.lock = threading.Lock()
        self.sessions: dict = {}           # id -> (Popen, job) or None while it starts
        self.handshakes = 0
        self.served = 0
        self.refused = 0
        # v0.181.345: {"reopen": callable(hello) -> reply}; v0.181.354: the table given is kept
        # (not copied), so _start can add the requests that need this server
        self.ops = ops if isinstance(ops, dict) else dict(ops or {})
        self.reader = str(reader or "")     # v0.181.345: one more account may read the file
        self.ops_running = 0
        self.requests = 0
        self._stop = threading.Event()
        self._n = 0

    # ---------------------------------------------------------------- lifecycle
    def start(self) -> "RelayServer":
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):     # Windows: no other process shares it
                s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            s.bind(("127.0.0.1", self.port_wanted))
            s.listen(MAX_HANDSHAKES)
            port = s.getsockname()[1]
            token = _rnd.token_urlsafe(32)
            self._write_file(port, token)
        except (OSError, ValueError):
            s.close()
            raise
        self.sock, self.port, self.token = s, port, token
        threading.Thread(target=self._accept, name="mcp-relay", daemon=True).start()
        self.log(f"Studio MCP relay listening on 127.0.0.1:{self.port} ({self.file})")
        return self

    def _write_file(self, port: int, token: str) -> None:
        """The file is made in a private folder of our own: the folder is locked before the
        file exists, so no handle opened on it beforehand can ever read the token. The file
        gets its own (not inherited) permissions too, then replaces the relay file."""
        self.file.parent.mkdir(parents=True, exist_ok=True)
        d = self.file.parent / f".mcp-relay-{_rnd.token_hex(8)}"
        os.mkdir(d, 0o700)                                 # ours alone: fails if it exists
        tmp = d / self.file.name
        try:
            why = self.locker(d)
            if why:
                raise OSError(f"the relay file could not be made private: {why}")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
                         0o600)
            try:
                os.write(fd, json.dumps({"v": PROTOCOL, "port": port, "token": token,
                                         "pid": os.getpid()}).encode("utf-8"))
            finally:
                os.close(fd)
            why = self.locker(tmp, self.reader) if self.reader else self.locker(tmp)
            if why:
                raise OSError(f"the relay file could not be made private: {why}")
            os.replace(tmp, self.file)
        finally:
            for x in (tmp, d):
                try:
                    os.unlink(x) if x is tmp else os.rmdir(x)
                except OSError:
                    pass

    def stop(self) -> None:
        """Quick: the listener closes and the file goes at once; the sessions' servers are
        ended in the background (a settings save waits for none of them)."""
        self._stop.set()
        if self.sock is not None:
            try:
                self.sock.shutdown(socket.SHUT_RDWR)       # wakes a blocked accept (POSIX)
            except OSError:
                pass
            try:
                self.sock.close()
            except OSError:
                pass
        with self.lock:
            live = [v for v in self.sessions.values() if v is not None]
        for p, job, once in live:
            threading.Thread(target=_kill, args=(p, job, once), daemon=True).start()
        # remove the file only while it is still this listener's (another client may have
        # started since and written its own)
        try:
            cur = json.loads(self.file.read_text(encoding="utf-8"))
            if cur.get("token") == self.token:
                self.file.unlink()
        except (OSError, ValueError, AttributeError):
            pass

    def _count_refusal(self, name: str) -> None:
        """v0.181.352 (D64): one refused or dropped message (name: the tool or method; '' for a
        line that named none)."""
        import re
        with self.lock:
            self.tools_refused += 1
            if name and not re.fullmatch(NAME_RE, name):
                name = "other"                  # a name the caller made up: counted, not shown
            if name:
                if name in self.refused_tools:
                    self.refused_tools.remove(name)
                self.refused_tools.append(name[:80])
                del self.refused_tools[:-5]

    def status(self) -> dict:
        with self.lock:
            return {"on": not self._stop.is_set(), "port": self.port, "file": str(self.file),
                    "sessions": len(self.sessions), "served": self.served,
                    "refused": self.refused, "requests": self.requests,
                    "tools_refused": self.tools_refused,           # v0.181.352 (D64)
                    "refused_tools": list(self.refused_tools),
                    "tools_limited": self.tools is not None}

    # ---------------------------------------------------------------- sessions
    def _accept(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with self.lock:
                busy = self.handshakes >= MAX_HANDSHAKES
                if not busy:
                    self.handshakes += 1
                else:
                    self.refused += 1
            if busy:
                try:
                    conn.close()
                except OSError:
                    pass
                continue
            threading.Thread(target=self._session, args=(conn,), daemon=True).start()

    def _refuse(self, conn: socket.socket, why: str) -> None:
        with self.lock:
            self.refused += 1
        try:
            conn.sendall((json.dumps({"ok": False, "error": why}) + "\n").encode("utf-8"))
        except OSError:
            pass
        try:
            conn.close()
        except OSError:
            pass

    def _hello(self, conn: socket.socket):
        try:
            line, rest = _read_line(conn, HANDSHAKE_MAX, time.monotonic() + HANDSHAKE_S)
            hello = json.loads(line.decode("utf-8"))
            if not isinstance(hello, dict):
                raise ValueError("not a JSON object")
            return hello, rest
        except (OSError, ValueError, UnicodeDecodeError) as e:
            return f"bad first line ({e})"[:200], b""
        finally:
            with self.lock:
                self.handshakes -= 1

    def _op(self, conn: socket.socket, op, hello: dict) -> None:
        """One request (OPS), answered with one line when it has ended; at most MAX_OPS run."""
        fn = self.ops.get(op) if isinstance(op, str) and op in OPS else None
        if fn is None:
            return self._refuse(conn, f"unknown request {op!r}" + (
                "" if self.ops else " (this client takes no requests)"))
        # a ping answers at once and is never refused for running reopens (it only shows the
        # relay runs); the others count towards MAX_OPS
        counted = op != "ping"
        with self.lock:
            full = counted and self.ops_running >= MAX_OPS
            if counted and not full:
                self.ops_running += 1
            if not full:
                self.requests += 1
        if full:
            return self._refuse(conn, f"{MAX_OPS} requests are running; try again later")
        def gone() -> bool:                 # the caller closed (its ssh session ended)
            try:                            # a request sends nothing more: read and drop it
                while True:
                    r, _, _ = select.select([conn], [], [], 0)
                    if not r:
                        return False
                    if conn.recv(4096) == b"":
                        return True
            except (OSError, ValueError):
                return True
        try:
            try:
                out = fn(hello, gone)
            except Exception as e:                                # noqa: BLE001
                out = {"ok": False, "state": "failed", "error": f"{type(e).__name__}: {e}"[:300]}
            if not isinstance(out, dict):
                out = {"ok": False, "error": "the request gave no answer"}
            try:
                conn.settimeout(10)
                conn.sendall((json.dumps(out) + "\n").encode("utf-8"))
            except OSError:
                pass
        finally:
            if counted:
                with self.lock:
                    self.ops_running -= 1
            try:
                conn.close()
            except OSError:
                pass

    def _session(self, conn: socket.socket) -> None:
        hello, rest = self._hello(conn)
        if isinstance(hello, str):
            return self._refuse(conn, hello)
        if type(hello.get("v")) is not int or hello.get("v") != PROTOCOL:
            return self._refuse(conn, f"protocol {hello.get('v')!r}; this client speaks {PROTOCOL}")
        if not hmac.compare_digest(str(hello.get("token") or "").encode("utf-8"),
                                   self.token.encode("utf-8")):
            return self._refuse(conn, "wrong token (read the relay file again)")
        if "op" in hello:                               # v0.181.345: a request, not a session
            return self._op(conn, hello.get("op"), hello)
        kind = hello.get("server")
        if kind not in KINDS:
            return self._refuse(conn, f"unknown server {kind!r} (known: {', '.join(KINDS)})")
        flt = None
        if self.tools is not None:          # v0.181.352 (D64)
            profile = hello.get("profile") or ""
            try:
                if not isinstance(profile, str):
                    raise ValueError("the profile is not a name")
                flt = _Filter(kind, allowed_tools(kind, profile, self.tools), self.game_dir,
                              self.log, self._count_refusal)
            except ValueError as e:
                return self._refuse(conn, str(e)[:200])
        try:
            argv = (self.commands or {}).get(kind) or server_argv(kind)
        except ValueError as e:
            return self._refuse(conn, str(e))
        with self.lock:
            full = len(self.sessions) >= self.max_sessions
            if not full:
                self._n += 1
                sid = self._n
                self.sessions[sid] = None
        if full:
            return self._refuse(conn, f"{self.max_sessions} relay sessions are open; try again later")
        kw = {}
        if _is_windows():
            kw["creationflags"] = _plat.no_window_flags()
        else:
            kw["start_new_session"] = True
        job = _job()
        try:
            p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, env=KEYS.without(), **kw)
        except OSError as e:
            with self.lock:
                self.sessions.pop(sid, None)
            if job is not None:
                from foundry_coordinator import procjob
                procjob._win_close(job, kill=False)
            return self._refuse(conn, f"{kind} server did not start: {e}"[:300])
        if job is not None:
            from foundry_coordinator import procjob
            procjob._win_assign(job, p)
        once = [False]
        with self.lock:
            self.sessions[sid] = (p, job, once)
        if self._stop.is_set():                         # stop() ran while this one started
            _kill(p, job, once)
            with self.lock:
                self.sessions.pop(sid, None)
            return self._refuse(conn, "the relay is stopping")
        with self.lock:
            self.served += 1
        tail = bytearray()
        ended = threading.Event()                       # we ended it (not its own exit)

        def err() -> None:
            while True:
                b = p.stderr.read1(4096)
                if not b:
                    return
                tail.extend(b)
                del tail[:-STDERR_KEEP]

        send = threading.Lock()                         # both threads write to the caller

        def to_caller(b: bytes) -> None:
            with send:
                conn.sendall(b)

        def up() -> None:                               # socket -> server stdin
            try:
                if flt is None:
                    if rest:
                        p.stdin.write(rest)
                        p.stdin.flush()
                    while True:
                        b = conn.recv(65536)
                        if not b:
                            break
                        p.stdin.write(b)
                        p.stdin.flush()
                else:                                   # v0.181.352 (D64): line by line
                    first = [rest]

                    def read() -> bytes:
                        if first[0]:
                            b, first[0] = first[0], b""
                            return b
                        return conn.recv(65536)
                    for line in _lines(read, MAX_UP_LINE):
                        fwd, answer = flt.up(line)
                        if answer:
                            to_caller(answer)
                        if fwd:
                            p.stdin.write(fwd)
                            p.stdin.flush()
            except _TooLong as e:
                self.log(f"Studio MCP relay: a {kind} session sent {e}: the session ended")
            except Exception:                           # noqa: BLE001 - the session ends below
                pass
            try:
                p.stdin.close()
            except (OSError, ValueError):
                pass
            # the caller is gone: the server gets GRACE_S to exit, then its whole tree is ended
            # (also when it exited and left a child holding its output open)
            try:
                p.wait(timeout=GRACE_S)
            except subprocess.TimeoutExpired:
                ended.set()
            _kill(p, job, once)

        try:
            conn.settimeout(None)
            conn.sendall((json.dumps({"ok": True, "server": kind}) + "\n").encode("utf-8"))
            threading.Thread(target=err, daemon=True).start()
            threading.Thread(target=up, daemon=True).start()
            if flt is None:
                while True:                             # server stdout -> socket
                    b = p.stdout.read1(65536)
                    if not b:
                        break
                    to_caller(b)
            else:                                       # v0.181.352 (D64): line by line
                for line in _lines(lambda: p.stdout.read1(65536), MAX_DOWN_LINE):
                    to_caller(flt.down(line))
        except _TooLong as e:
            self.log(f"Studio MCP relay: the {kind} server sent {e}: the session ended")
        except (OSError, ValueError):
            pass
        finally:
            if p.poll() is None:
                ended.set()                             # the relay ends it, not its own exit
            _kill(p, job, once)
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass
            with self.lock:
                self.sessions.pop(sid, None)
            rc = p.returncode
            if rc not in (0, None) and not self._stop.is_set() and not ended.is_set():
                t = bytes(tail).decode("utf-8", "replace").strip()
                self.log(f"Studio MCP relay: the {kind} server ended (exit {rc})"
                         + (f": {t[-300:]}" if t else ""))


# ------------------------------------------------------------------ the client's hooks
_follow = threading.Lock()


def _note(mgr, log) -> Callable[[str], None]:
    return log or (lambda s: mgr._event("client", s) if hasattr(mgr, "_event") else None)


def reopen_place(own: dict, hello: dict) -> tuple:
    """v0.181.354 (D62, B-06): why a reopen request is refused ('' = it may run) and whether the
    refusal is counted with the relay's refused calls. The place, universe and never-open list
    are the Studio account's own client settings (client.toml: account-setup.ps1 writes them
    from the reseed's pull), never the caller's: a request may name the place (the slot's
    studio-reopen sends the lanes account's slot.env), and then it must be the same one."""
    pid, uid = own.get("place_id"), own.get("universe_id")
    if not (type(pid) is int and pid > 0 and type(uid) is int and uid > 0):
        return ("the Studio client's settings name no place: run the reseed "
                "(account-setup writes the slot's place into them)"), False
    for key, mine in (("place_id", pid), ("universe_id", uid)):
        got = hello.get(key)
        if got is None:
            continue                    # not named: the client's own
        if type(got) is not int or got != mine:
            return (f"the request names {key} {str(got)[:24]!r}, not the place this slot's "
                    f"Studio client is set to ({mine}): a reopen opens only the slot's own "
                    "place (D62); the Studio client's settings are written by account-setup "
                    "at a change of user, or by install\\slot.ps1 -Repair"), True
    return "", False


def reopen_op(mgr, wait_s: float = REOPEN_WAIT_S, poll: float = 1.0,
              count: Optional[Callable[[str], None]] = None) -> Callable[..., dict]:
    """v0.181.345 (D49 W2): the "reopen" request. The client's own Studio reopen (studio.py),
    forced (a slot's Studio is ended when it asks to save, as the Linux slot's studio-reopen
    kills it). v0.181.354 (D62, B-06): on the place of the client's own settings only
    (reopen_place); a request naming another place is refused before anything runs and
    counted (`count`, the relay's refused calls: the Lead sees it). The answer comes when the
    job has ended, or after wait_s with the job going on; a caller that has gone stops the wait
    (its request slot is free again), not the job."""
    def run(hello: dict, gone: Callable[[], bool] = lambda: False) -> dict:
        reopen = getattr(mgr, "studio", None)
        if reopen is None:
            return {"ok": False, "state": "failed", "error": "this client has no Studio reopen"}
        # v0.181.354 (D62, B-06): the place as client.toml holds it now (account-setup rewrites
        # the file at every reseed; the running client's settings in memory are not reloaded)
        read = getattr(reopen, "reopen_settings", None)
        if not callable(read):
            read = getattr(reopen, "settings", None)
        own = read() if callable(read) else {}
        why, counted = reopen_place(own if isinstance(own, dict) else {}, hello)
        if why:
            if counted and count is not None:
                count("reopen")
            # no "state": the connector reads it as refused before any reopen (exit 2)
            return {"ok": False, "error": why}
        task = str(hello.get("task") or "")[:80] or "a slot gate"
        # no overrides: the job reads the client's own place and never-open list itself
        job = reopen.start(task=task, overrides={}, force=True)
        jid = str(job.get("job") or "")
        t0 = time.monotonic()
        while job.get("state") == "running" and time.monotonic() - t0 < wait_s:
            if gone():
                return {"ok": False, "state": "running", "job": jid,
                        "error": "the caller left; the reopen goes on in the client"}
            time.sleep(poll)
            job = reopen.get(jid) or job
        state = str(job.get("state") or "")
        if state == "running":
            return {"ok": False, "state": state, "job": jid,
                    "error": f"Studio's reopen had not ended after {int(wait_s)} s; it goes on "
                             f"in the client (job {jid})"}
        res = str(job.get("result") or "")
        return {"ok": state == "done", "state": state, "job": jid, "result": res,
                **({} if state == "done" else {"error": res or state})}
    return run


def ping_op(hello: dict, gone: Callable[[], bool] = lambda: False, relay=None) -> dict:
    """v0.181.346 (D49 W3): the "ping" request: the client runs its relay (the slot doctor's
    first check) and says its release. v0.181.352 (D64): with the relay's counts of refused
    calls (`foundry-slot status` prints them, so the coordinator's upkeep and the Lead see
    them)."""
    from . import __version__
    out = {"ok": True, "state": "done", "client": __version__}
    if relay is not None:
        st = relay.status()
        out.update({k: st.get(k) for k in ("tools_limited", "tools_refused", "refused_tools")})
    return out


def _start(mgr, cfg: dict, note: Callable[[str], None]) -> bool:
    st = cfg.get("studio") or {}
    try:
        import functools
        ops: dict = {}
        relay = RelayServer(relay_file(st), port=int(st.get("mcp_relay_port") or 0),
                            log=note, ops=ops, reader=str(st.get("mcp_relay_reader") or "").strip())
        # both requests need the relay (its counts), so they are added once it exists; the
        # server keeps this very table (v0.181.354: it kept a copy, so the ping added here in
        # v0.181.352 never reached it and was answered "unknown request")
        ops.update({"reopen": reopen_op(mgr, count=lambda name: relay._count_refusal(name)),
                    "ping": functools.partial(ping_op, relay=relay)})
        mgr.mcp_relay = relay.start()
        mgr.mcp_relay_error = ""
        return True
    except (OSError, ValueError) as e:
        mgr.mcp_relay = None
        why = f"{e}"
        f = relay_file(st)
        # the private folder's name is new at each try: said as one name, so a failure that
        # lasts is noted once
        import re as _re
        why = _re.sub(r"[^\s'\"]*\.mcp-relay-[0-9a-f]{16}[^\s'\"]*", f"<new {f.name}>", why)[:300]
        if why != getattr(mgr, "mcp_relay_error", ""):  # said once, not at every retry
            note(f"Studio MCP relay did not start: {why} (tried again every {RETRY_S:.0f} s "
                 "while it is on)")
        mgr.mcp_relay_error = why
        return False


def follow_setting(mgr, cfg: Optional[dict] = None,
                   log: Optional[Callable[[str], None]] = None) -> str:
    """At the client's start and after a settings save: the relay follows studio.mcp_relay and
    its port and file at once. Starts one only inside the client's run loop (mgr.relay_stop
    set by `foundry-client run`), so a manager in a test or a tool never listens. Returns
    stopped / started / restarted / unchanged / not started / failed (mgr.mcp_relay_error
    says why)."""
    note = _note(mgr, log)
    with _follow:
        if getattr(mgr, "mcp_relay_closed", False):     # the client is exiting
            return "unchanged"
        cfg = cfg if cfg is not None else mgr.cfg       # keep(): the settings as they are now
        st = cfg.get("studio") or {}
        on = st.get("mcp_relay") is True
        cur = getattr(mgr, "mcp_relay", None)
        if cur is not None and (not on or cur.port_wanted != int(st.get("mcp_relay_port") or 0)
                                or cur.file != relay_file(st)
                                or cur.reader != str(st.get("mcp_relay_reader") or "").strip()):
            cur.stop()
            mgr.mcp_relay = None
            if not on:
                note("Studio MCP relay stopped (studio.mcp_relay is off)")
                return "stopped"
            was = "restarted"
        elif cur is not None:
            return "unchanged"
        elif not on:
            mgr.mcp_relay_error = ""
            return "unchanged"
        else:
            was = "started"
        if getattr(mgr, "relay_stop", None) is None:
            return "not started"
        return was if _start(mgr, cfg, note) else "failed"


def keep(mgr, stop: threading.Event, every: float = RETRY_S) -> threading.Thread:
    """While studio.mcp_relay is on and no relay runs (a port in use, a file that could not be
    written), try again every `every` seconds until `stop` is set."""
    def loop() -> None:
        while not stop.wait(every):
            if getattr(mgr, "mcp_relay", None) is None:
                follow_setting(mgr)                     # reads mgr.cfg under the lock
    t = threading.Thread(target=loop, name="mcp-relay-keep", daemon=True)
    t.start()
    return t


def shutdown(mgr) -> None:
    """The client exits: the relay stops and no retry starts another."""
    with _follow:
        mgr.mcp_relay_closed = True
        cur = getattr(mgr, "mcp_relay", None)
        mgr.mcp_relay = None
    if cur is not None:
        cur.stop()


def status(mgr) -> dict:
    relay = getattr(mgr, "mcp_relay", None)
    if relay is not None:
        return relay.status()
    out = {"on": False}
    if getattr(mgr, "mcp_relay_error", ""):
        out["error"] = mgr.mcp_relay_error
    return out


# ------------------------------------------------------------------ the connector
def _err(err):
    return err or (lambda s: (sys.stderr.write(s + "\n"), sys.stderr.flush()))


def _ask(file: str, extra: dict, wait_s: float, err: Callable[[str], None]):
    """Send the first line (the token from the relay file, and `extra`) and read the answer
    line: (socket, reply, bytes after it), or an exit code (2) once `err` has said why."""
    path = file or os.environ.get("FOUNDRY_MCP_RELAY_FILE") or str(default_file())
    try:
        info = json.loads(Path(path).read_text(encoding="utf-8"))
        port, token = int(info["port"]), str(info["token"])
    except (OSError, ValueError, KeyError, TypeError) as e:
        err(f"mcp-relay: no Studio MCP relay to reach ({path}: {e}); the Foundry Client in "
            "the Studio account's session runs it (studio.mcp_relay)")
        return 2
    s = None
    try:
        s = socket.create_connection(("127.0.0.1", port), timeout=ASK_S)
        s.sendall((json.dumps({"v": PROTOCOL, "token": token, **extra}) + "\n").encode("utf-8"))
        line, rest = _read_line(s, HANDSHAKE_MAX, time.monotonic() + wait_s)
        reply = json.loads(line.decode("utf-8") or "{}")
    except (OSError, ValueError) as e:
        if s is not None:
            s.close()
        err(f"mcp-relay: the relay on 127.0.0.1:{port} did not answer ({e})")
        return 2
    if not isinstance(reply, dict):
        reply = {"ok": False, "error": repr(reply)[:200]}
    return s, reply, rest


def connect(kind: str, file: str = "", stdin_fd: int = 0, stdout_fd: int = 1,
            err: Callable[[str], None] = None, profile: str = "") -> int:
    """Pass this process's stdin and stdout through the client's relay to one Studio MCP
    server. Exit codes: 0 the session ended, 2 refused or no relay to reach.
    v0.181.352 (D64): `profile` ("lane") asks for the tighter lane tool list (context only)."""
    err = _err(err)
    # v0.181.352: a lane's Kilo on the slot asks with FOUNDRY_MCP_PROFILE (an older checkout
    # ignores it; it would refuse an unknown flag)
    if not profile and os.environ.get("FOUNDRY_MCP_PROFILE", "") in PROFILES:
        profile = os.environ["FOUNDRY_MCP_PROFILE"]
    got = _ask(file, {"server": kind, **({"profile": profile} if profile else {})},
               ASK_S, err)
    if isinstance(got, int):
        return got
    s, reply, rest = got
    if reply.get("ok") is not True:
        err(f"mcp-relay: refused: {reply.get('error')}")
        s.close()
        return 2
    s.settimeout(None)

    def write_all(fd: int, b: bytes) -> None:
        while b:
            n = os.write(fd, b)
            b = b[n:]

    def up() -> None:                                   # our stdin -> the server
        try:
            while True:
                b = os.read(stdin_fd, 65536)
                if not b:
                    break
                s.sendall(b)
        except OSError:
            pass
        try:
            s.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    threading.Thread(target=up, daemon=True).start()
    try:
        if rest:
            write_all(stdout_fd, rest)
        while True:
            b = s.recv(65536)
            if not b:
                break
            write_all(stdout_fd, b)
    except OSError:
        pass
    finally:
        s.close()
    return 0


def read_slot_env(path: str) -> dict:
    """The slot's router settings as slot-secrets writes them (slot.env): {place_id,
    universe_id, never} from STUDIO_OPEN and ROJO_NEVER_PLACE_IDS; {} for anything unread."""
    import re
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return {}
    out, vals = {}, {}
    for line in text.splitlines():
        m = re.match(r"\s*(STUDIO_OPEN|ROJO_NEVER_PLACE_IDS)=['\"]?([^'\"]*)['\"]?\s*$", line)
        if m:
            vals[m.group(1)] = m.group(2)
    link = vals.get("STUDIO_OPEN", "")
    for key, name in (("place_id", "placeId"), ("universe_id", "universeId")):
        m = re.search(r"(?:^|\+)" + name + r":(\d{1,16})(?:\+|$)", link)
        if m and int(m.group(1)) > 0:
            out[key] = int(m.group(1))
    never = [int(x) for x in vals.get("ROJO_NEVER_PLACE_IDS", "").split()
             if x.isdigit() and len(x) <= 16 and int(x) > 0][:50]
    if never:
        out["never"] = never
    return out


def default_slot_env() -> str:
    """Where slot-secrets writes the slot's router settings for the account running it."""
    return str(Path.home() / ".config" / "foundry-slot" / "slot.env")


def reopen(file: str = "", slot_env: str = "", task: str = "",
           out: Callable[[str], None] = print, err: Callable[[str], None] = None,
           wait_s: float = REOPEN_WAIT_S + 60) -> int:
    """v0.181.345: ask the client to reopen Studio and wait for it. Exit codes: 0 Studio is
    back, 1 the reopen failed (the line says why), 2 no relay to reach or refused."""
    err = _err(err)
    req = {"op": "reopen", "task": str(task or "")[:80],
           **read_slot_env(slot_env or default_slot_env())}
    got = _ask(file, req, wait_s, err)
    if isinstance(got, int):
        return got
    s, reply, _ = got
    s.close()
    if reply.get("ok") is True:
        out(f"studio-reopen: Studio is back ({str(reply.get('result') or 'reopened')[:300]})")
        return 0
    why = str(reply.get("error") or reply.get("state") or "no reason given")[:400]
    if "state" not in reply:                    # the relay refused before any reopen
        err(f"mcp-relay: refused: {why}")
        return 2
    out(f"studio-reopen: Studio was not reopened: {why}")
    return 1


def ping(file: str = "", out: Callable[[str], None] = print,
         err: Callable[[str], None] = None) -> int:
    """v0.181.346: is the Studio account's client running its relay? Exit 0 it answered (a
    client older than v0.181.346 answers "unknown request": it runs the relay all the same),
    2 no relay to reach, refused or no answer."""
    err = _err(err)
    got = _ask(file, {"op": "ping"}, ASK_S, err)
    if isinstance(got, int):
        return got
    s, reply, _ = got
    s.close()
    if reply.get("ok") is True:
        out(f"relay: the Studio account's client answers (Foundry {str(reply.get('client'))[:20]})")
        out(relay_tools_line(reply))
        return 0
    why = str(reply.get("error") or "no reason given")[:300]
    # v0.181.345 answers "unknown request"; v0.181.344 reads no op and asks for a server
    if why.startswith(("unknown request", "unknown server")):
        out("relay: the Studio account's client answers (older than v0.181.346)")
        out(relay_tools_line({}))                       # v0.181.352: so no limit either
        return 0
    err(f"mcp-relay: refused: {why}")
    return 2


def relay_tools_line(reply: dict) -> str:
    """v0.181.352 (D64): `relay-tools: ...` from a ping's answer, as `foundry-slot status`
    prints it for the coordinator (slotkeep.parse_status): "limited, <n> refused[ (last: a,
    b)]", or "not limited (client older than v0.181.352)". Names: tool-shaped only (NAME_RE)."""
    import re
    if "tools_limited" not in reply:
        return "relay-tools: not limited (client older than v0.181.352)"
    if reply.get("tools_limited") is not True:
        return "relay-tools: not limited (the relay lets every tool through)"
    n = reply.get("tools_refused")
    n = n if type(n) is int and n >= 0 else 0
    names = [x for x in (reply.get("refused_tools") or [])
             if isinstance(x, str) and (x == "other" or re.fullmatch(NAME_RE, x))][-5:]
    return f"relay-tools: limited, {n} refused" + (f" (last: {', '.join(names)})" if names else "")


RPC_LINE_MAX = 8 * 1024 * 1024  # the luau probe's longest JSON-RPC line
LUAU_WAIT_MS = 8000           # the Studio plugin polls its MCP server; time for it to attach


def _rpc_lines(s: socket.socket, buf: bytes, deadline: float):
    """JSON-RPC messages read from the relay socket, one per line, until the deadline."""
    while True:
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            try:
                msg = json.loads(line.decode("utf-8", "replace") or "null")
            except ValueError:
                continue
            if isinstance(msg, dict):
                yield msg
        left = deadline - time.monotonic()
        if left <= 0:
            return
        s.settimeout(min(left, 5.0))
        try:
            chunk = s.recv(65536)
        except socket.timeout:
            continue
        except OSError:
            return
        if not chunk:
            return
        buf += chunk
        if len(buf) > RPC_LINE_MAX:             # one line past this is no answer we read
            return


def luau(code: str, server: str = "community", file: str = "", wait_ms: int = LUAU_WAIT_MS,
         timeout: float = 180.0, out: Callable[[str], None] = print,
         err: Callable[[str], None] = None, nap: Callable[[float], None] = time.sleep) -> int:
    """v0.181.346 (D49 W3): run `code` in the slot's Studio through one relay session to a
    Studio MCP server (initialize, then tools/call execute_luau) and print the answer's text.
    Exit 0 Studio answered, 1 it did not (the line says why), 2 no relay to reach or refused."""
    err = _err(err)
    got = _ask(file, {"server": server}, ASK_S, err)
    if isinstance(got, int):
        return got
    s, reply, rest = got
    if reply.get("ok") is not True:
        err(f"mcp-relay: refused: {reply.get('error')}")
        s.close()
        return 2
    deadline = time.monotonic() + max(1.0, float(timeout))
    msgs = None

    def send(obj: dict) -> None:
        s.settimeout(10)
        s.sendall((json.dumps(obj) + "\n").encode("utf-8"))

    def answer(want: int):
        for msg in msgs:
            if msg.get("id") == want and ("result" in msg or "error" in msg):
                return msg
        return None
    try:
        msgs = _rpc_lines(s, rest, deadline)
        send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "foundry-slot-doctor", "version": "1"}}})
        if answer(1) is None:
            out("luau: the Studio MCP server did not answer initialize")
            return 1
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        nap(max(0, int(wait_ms)) / 1000.0)
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
              "params": {"name": "execute_luau", "arguments": {"code": code}}})
        msg = answer(2)
    except OSError as e:
        out(f"luau: the relay session ended ({e})")
        return 1
    finally:
        s.close()
    if msg is None:
        out(f"luau: no answer from Studio within {int(timeout)} s")
        return 1
    if "error" in msg:
        out(f"luau: error {json.dumps(msg['error'])[:300]}")
        return 1
    res = msg.get("result") if isinstance(msg.get("result"), dict) else {}
    texts = [str(c.get("text") or "") for c in (res.get("content") or [])
             if isinstance(c, dict) and c.get("type") == "text"]
    out("\n".join(texts) if texts else json.dumps(res)[:2000])
    return 1 if res.get("isError") else 0


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="python -m foundry_client.mcp_relay")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("connect", help="pass stdin/stdout to a Studio MCP server through the relay")
    c.add_argument("server", choices=KINDS)
    c.add_argument("--file", default="", help="the relay file (default: FOUNDRY_MCP_RELAY_FILE, "
                                              f"else {SLOT_FILE} on Windows)")
    c.add_argument("--profile", default="", choices=["", *sorted(PROFILES)],
                   help="v0.181.352 (D64): lane = the lanes' tighter tool list (context only)")
    ro = sub.add_parser("reopen", help="reopen Studio through the client (a slot's studio-reopen)")
    ro.add_argument("--file", default="", help="the relay file (as for connect)")
    ro.add_argument("--slot-env", default="", help="the slot's router settings (default: "
                                                   "~/.config/foundry-slot/slot.env)")
    ro.add_argument("--task", default="")
    pg = sub.add_parser("ping", help="is the Studio account's client running its relay?")
    pg.add_argument("--file", default="", help="the relay file (as for connect)")
    lu = sub.add_parser("luau", help="run Luau in the slot's Studio through the relay")
    lu.add_argument("--code", required=True)
    lu.add_argument("--server", choices=KINDS, default="community")
    lu.add_argument("--file", default="", help="the relay file (as for connect)")
    lu.add_argument("--wait-ms", type=int, default=LUAU_WAIT_MS)
    lu.add_argument("--timeout", type=float, default=180.0)
    a = ap.parse_args(argv)
    if a.cmd == "reopen":
        return reopen(a.file, a.slot_env, a.task)
    if a.cmd == "ping":
        return ping(a.file)
    if a.cmd == "luau":
        return luau(a.code, a.server, a.file, a.wait_ms, a.timeout)
    if _is_windows():
        import msvcrt
        msvcrt.setmode(0, os.O_BINARY)
        msvcrt.setmode(1, os.O_BINARY)
    return connect(a.server, a.file, profile=a.profile)


if __name__ == "__main__":
    sys.exit(main())
