"""What each managed component is: how to start it, how to tell it is healthy, and
whether a restart must wait for a safe point (no live coding session)."""
from __future__ import annotations
import foundry_platform as _plat
from foundry_platform import keys as KEYS

import json
import os
import re
import shutil
import socket
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from foundry_automation import service_map as SM

from . import secrets
from .config import SERVICE_COMPONENTS, expand
from .probe import basic_auth, get_json, pid_alive, port_owner_pid

# task states in which a live session may be writing (a paused/blocked task's idle
# session does not block a restart; the old deploy probe waited on those forever)
ACTIVE = ("READY", "IMPLEMENTING", "VERIFYING", "REVIEWING", "CHANGES_REQUIRED", "APPROVED",
          "CLOSING")


@dataclass
class Spec:
    name: str
    label: str
    argv: list
    cwd: str = ""
    env: dict = field(default_factory=dict)
    secrets: list = field(default_factory=list)
    # (ok, detail) or (ok, detail, info dict)
    health: Optional[Callable[[], tuple]] = None
    safe_restart: bool = False
    after: list = field(default_factory=list)
    port: int = 0                  # the port it listens on (0 = none)
    owner_pid: Optional[Callable[[], Optional[int]]] = None   # who runs it, if not launched by us
    problem: str = ""              # why it can't start (missing binary, missing folder)
    # v0.181.354 (D62, D65/B-12): who listens on its port, (verdict, detail): called with None
    # before a start and with our process's pid after it (rojo_port_check; Rojo only)
    port_guard: Optional[Callable[..., tuple]] = None


def self_argv() -> list:
    """How to run this client itself (frozen bundle or source). A bundle ships a
    windowless tray program (FoundryClient) and a console twin (foundry-client); child
    processes and commands use the console one so their output reaches the logs."""
    if getattr(sys, "frozen", False):
        d = Path(sys.executable).parent
        con = d / ("foundry-client.exe" if _plat.is_windows() else "foundry-client")
        return [str(con if con.is_file() else sys.executable)]
    return [console_python(sys.executable), "-m", "foundry_client"]


def frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def restore_library_path(environ=None, is_frozen=None, os_name: str = "") -> bool:
    """A frozen Linux client: PyInstaller's bootloader puts the bundle's folder first on
    LD_LIBRARY_PATH and keeps the original in LD_LIBRARY_PATH_ORIG. The programs this client
    starts (the venv's python for the coordinator and the supervisor, git, kilo, npm) must not
    load the bundle's libssl / libcrypto / libsqlite3: they get the original back, or none.
    The client itself is unaffected (the loader read the variable when it started)."""
    env = os.environ if environ is None else environ
    if not (frozen() if is_frozen is None else is_frozen):
        return False
    if (os_name or ("windows" if _plat.is_windows() else "linux")) == "windows":
        return False
    orig = env.get("LD_LIBRARY_PATH_ORIG")
    if orig:
        env["LD_LIBRARY_PATH"] = orig
    else:
        env.pop("LD_LIBRARY_PATH", None)
    return True


def library_env(environ=None, is_frozen=None, os_name: str = "") -> dict:
    """The LD_LIBRARY_PATH a child of a frozen Linux client gets ({} elsewhere, or when the
    original was empty: restore_library_path then removed it from this process's own)."""
    env = dict(os.environ if environ is None else environ)
    if not restore_library_path(env, is_frozen, os_name):
        return {}
    return {"LD_LIBRARY_PATH": env["LD_LIBRARY_PATH"]} if env.get("LD_LIBRARY_PATH") else {}


def venv_python(cfg: dict) -> str:
    """The Python of the Foundry venv beside the deploy checkout, or ''. The workstation layout
    (foundry_client/workstation.py) is <root>/app (workspace.deploy) + <root>/venv; a developer
    checkout may hold its own .venv or venv. workspace.venv names it outright."""
    ws = cfg.get("workspace") or {}
    deploy = expand(ws.get("deploy") or "")
    cands = []
    if ws.get("venv"):
        cands.append(expand(ws["venv"]))
    if deploy:
        d = os.path.normpath(deploy)
        cands += [os.path.join(os.path.dirname(d), "venv"), os.path.join(d, ".venv"),
                  os.path.join(d, "venv")]
    rel = ("Scripts", "python.exe") if _plat.is_windows() else ("bin", "python")
    for v in cands:
        p = os.path.join(v, *rel)
        if os.path.isfile(p):
            return p
    return ""


def manager_python(cfg: dict) -> str:
    """B1 (v0.181.300): an installed (frozen) Foundry Client is a manager only. The coordinator,
    the upgrade supervisor and the kilo.jsonc generator run the deploy checkout's code from its
    venv, so Update now (which moves that checkout) really moves them. '' when this client is
    not frozen (a source install runs its own Python, which is the venv) or no venv holding the
    deploy checkout is there."""
    if not frozen():
        return ""
    deploy = expand((cfg.get("workspace") or {}).get("deploy") or "")
    if not deploy or not os.path.isdir(os.path.join(deploy, "foundry_client")):
        return ""
    return venv_python(cfg)


def stack_argv(cfg: dict) -> list:
    """How to run the coordinator / supervisor CLIs: the deploy checkout's venv when this is a
    frozen manager with one (manager_python), else this client itself (self_argv)."""
    py = manager_python(cfg)
    return [console_python(py), "-m", "foundry_client"] if py else self_argv()


def deploy_version(cfg: dict) -> str:
    """__version__ in the deploy checkout's working tree ('' when there is none)."""
    deploy = expand((cfg.get("workspace") or {}).get("deploy") or "")
    return tree_version(deploy) if deploy else ""


def launch_version(cfg: dict) -> str:
    """__version__ in the tree a coordinator started now would run (v0.181.391). An
    installed manager with its venv (manager_python): the deploy checkout; with no such
    venv: '', it runs the code it was built with, which no checkout moves. A source
    install starts it with the deploy checkout as its working folder, so a checkout that
    holds the packages is the code that runs; else this client's own tree."""
    if frozen():
        return deploy_version(cfg) if manager_python(cfg) else ""
    deploy = expand((cfg.get("workspace") or {}).get("deploy") or "")
    if deploy and os.path.isdir(os.path.join(deploy, "foundry_client")):
        return tree_version(deploy)
    return tree_version(str(Path(__file__).resolve().parent.parent))


def tree_version(root: str) -> str:
    """__version__ as the files under `root` say it now ('' when they do not)."""
    try:
        with open(os.path.join(root, "foundry_router", "__init__.py"), encoding="utf-8") as f:
            for line in f:
                if line.startswith("__version__"):
                    return line.split("=", 1)[1].strip().strip("\"'")
    except OSError:
        pass
    return ""


def reported_version(cfg: dict, own: str = "") -> str:
    """The Foundry version this stack runs, for heartbeats and Fleet: the deploy checkout's
    when a frozen manager runs the coordinator from it (B1), else this client's own."""
    if own == "":
        from . import __version__ as own
    if manager_python(cfg):
        return deploy_version(cfg) or own
    return own


def console_python(exe: str) -> str:
    """python.exe beside a pythonw.exe (Windows source install). A windowless parent
    gives every console child it starts (each `git` of the coordinator's tick) a new,
    briefly flashing window; started from python.exe with CREATE_NO_WINDOW the child
    owns one hidden console that its own children reuse."""
    p = Path(exe)
    if _plat.is_windows() and p.name.lower() == "pythonw.exe":
        con = p.with_name("python.exe")
        if con.is_file():
            return str(con)
    return exe


def port_open(port: int, host: str = "127.0.0.1", timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def find_binary(configured: str, names: list[str], extra: list[str] = ()) -> str:
    if configured:
        p = expand(configured)
        return p if os.path.isfile(p) else ""
    for n in names:
        w = shutil.which(n)
        if w:
            return w
    for p in extra:
        p = expand(p)
        if os.path.isfile(p):
            return p
    return ""


def heartbeat_age(state_dir: str) -> Optional[float]:
    p = Path(expand(state_dir)) / "coordinator.heartbeat"
    try:
        # v0.181.356: read with delete sharing, so the coordinator's write lands meanwhile
        hb = json.loads(_plat.read_shared(str(p)))
        return time.time() - float(hb.get("ts") or 0)
    except (OSError, ValueError):
        return None


def pid_alive(pid) -> bool:
    try:
        pid = int(pid or 0)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if _plat.is_windows():
        import ctypes
        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x1000, False, pid)              # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = k.GetExitCodeProcess(h, ctypes.byref(code))
        k.CloseHandle(h)
        return bool(ok) and code.value == 259                # STILL_ACTIVE
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def safe_point(state_dir: str, game_dir: str = "") -> tuple[bool, str]:
    """True when nothing of the coordinator's is working (read-only DB probe):
    no live session of an active task, no lead or repair session in flight
    (recovery_actions started), no studio_gate runner (a fast-lane run whose pid is
    alive, or the runner lock under `game_dir/.plan/tmp/gate` held by a live pid).
    W1.9: the old probe counted implementer sessions only, so a restart could kill
    a lead session editing a BLOCKED task or the detached gate runner."""
    db = Path(expand(state_dir)) / "coordinator.sqlite"
    busy: list[str] = []
    if db.is_file():
        try:
            c = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=5)
            try:
                q = ("SELECT count(*) FROM sessions s JOIN tasks t ON t.project_id=s.project_id "
                     "AND t.task_id=s.task_id WHERE s.status NOT IN ('ended','aborted','created') "
                     f"AND t.state IN ({','.join('?' * len(ACTIVE))})")
                live = c.execute(q, ACTIVE).fetchone()[0]
                if live:
                    busy.append(f"{live} session(s) working")
                busy += _lead_busy(c)
                busy += _runner_busy(c)
            finally:
                c.close()
        except sqlite3.Error as e:
            return False, f"cannot read the coordinator database ({e})"
    else:
        if not game_dir:
            return True, "no coordinator database"
    lock = _lock_busy(game_dir)
    if lock:
        busy.append(lock)
    return (not busy), ("safe" if not busy else "; ".join(busy))


_CASE_CLOSED = ("RESOLVED", "CANCELLED")
_SESSION_OVER = ("ended", "aborted")


def _lead_busy(c) -> list[str]:
    """Lead / repair sessions in flight (the lead edits a BLOCKED task, so the task
    state alone never shows it).

    v0.181.388: a started row counts only while it can still be a session: its case is
    open, and the session it names, when it names one, is not recorded as over. A row left
    behind by a case that was cancelled weeks ago counted as "1 lead session in flight" for
    ever, so no safe point ever came and every restart had to be forced."""
    try:
        rows = c.execute("SELECT case_id, detail FROM recovery_actions WHERE kind IN "
                         "('lead_call','repair_session') AND status='started'").fetchall()
    except sqlite3.Error:
        try:                                        # an older table without `detail`
            rows = [(r[0], None) for r in c.execute(
                "SELECT case_id FROM recovery_actions WHERE kind IN "
                "('lead_call','repair_session') AND status='started'").fetchall()]
        except sqlite3.Error:
            return []                               # no lead tables: no lead
    n = sum(1 for case_id, detail in rows
            if not _case_closed(c, case_id) and not _session_over(c, detail))
    return [f"{n} lead session(s) in flight"] if n else []


def _case_closed(c, case_id) -> bool:
    """Is the row's case resolved, cancelled or gone? (No cases table: it cannot be told, so
    the row counts, as before.)"""
    try:
        r = c.execute("SELECT state FROM recovery_cases WHERE case_id=?", (case_id,)).fetchone()
    except sqlite3.Error:
        return False
    return r is None or str(r[0] or "") in _CASE_CLOSED


def _session_over(c, detail) -> bool:
    """Does the row name a session whose record says it is over? A row that names none (the
    call is still being made) is not over, and neither is one whose session has no record: a
    session taken up again after a restart can be at work without one, and the coordinator
    never removes a record."""
    try:
        sid = str((json.loads(detail or "{}") or {}).get("session_id") or "")
    except (ValueError, TypeError, AttributeError):
        sid = ""
    if not sid:
        return False
    try:
        r = c.execute("SELECT status, ended_ts FROM sessions WHERE session_id=?", (sid,)).fetchone()
    except sqlite3.Error:
        try:
            r = c.execute("SELECT status, NULL FROM sessions WHERE session_id=?", (sid,)).fetchone()
        except sqlite3.Error:
            return False
    return r is not None and (str(r[0] or "") in _SESSION_OVER or bool(r[1]))


def _runner_busy(c) -> list[str]:
    """A fast-lane studio_gate runner the coordinator started and whose pid lives."""
    try:
        rows = c.execute("SELECT task_id, data FROM tasks WHERE state='VERIFYING'").fetchall()
    except sqlite3.Error:
        return []
    out = []
    for task_id, data in rows:
        try:
            run = ((json.loads(data or "{}").get("fast_lane") or {}).get("run")) or {}
        except (TypeError, ValueError):
            continue
        if run.get("pid") and pid_alive(run.get("pid")):
            out.append(f"gate runner pid {run['pid']} ({task_id})")
    return out


def _lock_busy(game_dir: str) -> str:
    if not game_dir:
        return ""
    p = Path(expand(game_dir)) / ".plan" / "tmp" / "gate" / "runner.lock"
    try:
        cur = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    pid = (cur or {}).get("pid") if isinstance(cur, dict) else None
    if pid and pid_alive(pid):
        return f"gate runner lock held by pid {pid} ({(cur or {}).get('sprint') or '?'})"
    return ""


def kilo_port(comps: dict) -> int:
    """v0.181.298: the Kilo server's port, never the OpenCode server's while that one is on
    (config validation refuses the same port; this keeps a start from taking it anyway:
    0 / unset is 4096, and a clash moves Kilo to 4096, or 4095 when OpenCode has 4096)."""
    from foundry_automation.agent_backends import KILO, OPENCODE
    k = comps.get("kilo") or {}
    o = comps.get("opencode") or {}
    try:
        port = int(k.get("port") or KILO.default_port)
    except (TypeError, ValueError):
        port = KILO.default_port
    if o.get("enabled"):
        try:
            oport = int(o.get("port") or OPENCODE.default_port)
        except (TypeError, ValueError):
            oport = OPENCODE.default_port
        if port == oport:
            port = KILO.default_port if KILO.default_port != oport else KILO.default_port - 1
    return port


def opencode_port(comps: dict) -> int:
    """The port this client's OpenCode server uses (or would use): components.opencode.port,
    0 / unset / not a number = OpenCode's default (4120 since v0.181.303; a settings file
    made before keeps 4097 through config.load)."""
    from foundry_automation.agent_backends import OPENCODE
    try:
        return int((comps.get("opencode") or {}).get("port") or OPENCODE.default_port)
    except (TypeError, ValueError):
        return OPENCODE.default_port


def coordinator_env(cfg: dict) -> dict:
    """The coordinator's environment: components.coordinator.env plus, v0.181.303, this
    client's OpenCode server port (agent_backends.OPENCODE_PORT_ENV), which a project with no
    client url and no [automation] opencode_port connects to. A value set in env wins."""
    from foundry_automation.agent_backends import OPENCODE_PORT_ENV
    c = (cfg.get("components") or {}).get("coordinator") or {}
    return {OPENCODE_PORT_ENV: str(opencode_port(cfg.get("components") or {})),
            **(c.get("env") or {})}


def kit_rojo_port(game_dir: str) -> int:
    """A Roblox kit game's game.toml [ports] rojo ([game] kit_version set), else 0 (AU and
    any game without the kit's game.toml)."""
    try:
        import tomllib
        with open(os.path.join(game_dir or "", "game.toml"), "rb") as f:
            d = tomllib.load(f)
    except (OSError, ValueError):
        return 0
    if not isinstance(d, dict) or not (d.get("game") or {}).get("kit_version"):
        return 0
    port = (d.get("ports") or {}).get("rojo")
    return port if isinstance(port, int) and not isinstance(port, bool) and 0 < port < 65536 \
        else 0


def build(cfg: dict) -> dict[str, Spec]:
    cl, ws, comps = cfg["client"], cfg["workspace"], cfg["components"]
    state = expand(cl["state_dir"])
    game, profiles, deploy = expand(ws["game"]), expand(ws["profiles"]), expand(ws["deploy"])
    out: dict[str, Spec] = {}

    k = comps["kilo"]
    kilo = find_binary(k.get("path", ""), ["kilo", "kilo.cmd"],
                       ["~/AppData/Roaming/npm/kilo.cmd", "~/.npm-global/bin/kilo"])
    port = kilo_port(comps)
    out["kilo"] = Spec("kilo", "Kilo server",
                       [kilo, "serve", "--hostname", str(k.get("hostname") or "127.0.0.1"), "--port", str(port),
                        *k["args"]],
                       cwd=game, env=k.get("env") or {}, secrets=k.get("secrets") or [],
                       health=lambda: kilo_health(port),
                       port=port, owner_pid=lambda: port_owner_pid(port),
                       safe_restart=bool(k.get("safe_restart", True)),
                       problem="" if kilo else "kilo was not found; set its path in Settings")

    o = comps.get("opencode") or {}
    if o:                       # always built (the manager tracks every component); `enabled` runs it
        from foundry_automation.agent_backends import OPENCODE
        oc = find_binary(o.get("path", ""), list(OPENCODE.binaries), list(OPENCODE.npm_fallbacks))
        oport = opencode_port(comps)
        ocwd = expand(o.get("cwd") or "") or game
        out["opencode"] = Spec(
            "opencode", "OpenCode server",
            [oc, "serve", "--hostname", str(o.get("hostname") or "127.0.0.1"), "--port", str(oport),
             *(o.get("args") or [])],
            cwd=ocwd, env=o.get("env") or {}, secrets=o.get("secrets") or [],
            health=lambda: opencode_health(oport),
            port=oport, owner_pid=lambda: port_owner_pid(oport),
            safe_restart=bool(o.get("safe_restart", True)),
            problem="" if oc else "opencode was not found; install it (npm i -g @opencode/cli) "
                                  "or set its path in Settings")

    c = comps["coordinator"]
    me = self_argv()
    # B1: a frozen manager runs the coordinator and the supervisor from the deploy venv
    stack = stack_argv(cfg)
    mpy = manager_python(cfg)
    out["coordinator"] = Spec(
        "coordinator", "Coordinator",
        [*stack, "coordinator", "--state", state, "--profiles", profiles, "run", "--poll",
         str(c.get("poll_seconds") or 3), "--control", "--telemetry", *c["args"]],
        cwd=deploy or profiles, env=coordinator_env(cfg), secrets=c.get("secrets") or [],
        health=lambda: _hb_health(state), safe_restart=bool(c.get("safe_restart", True)),
        owner_pid=lambda: heartbeat_pid(state),
        after=c.get("after") or [],
        problem="" if profiles and os.path.isdir(profiles) else
        "set the coordinator profiles folder in Settings")

    s = comps["supervisor"]
    restart_coord = " ".join(_q(x) for x in [*me, "restart", "coordinator", "--wait"])
    out["supervisor"] = Spec(
        "supervisor", "Upgrade supervisor",
        [*stack, "supervisor", "--state", state, "--repo", deploy, "--profiles", profiles,
         "--coordinator-cmd", restart_coord,
         *(["--python", mpy] if mpy else [] if frozen() else ["--python", sys.executable]),
         "--loop", *s["args"]],
        cwd=deploy, env=s.get("env") or {}, secrets=s.get("secrets") or [],
        after=s.get("after") or [],
        # found through <state>/supervisor.loop.json, so a restarted client adopts the
        # running loop instead of starting a second one (2026-11-23: five ran)
        health=lambda: supervisor_health(state), owner_pid=lambda: supervisor_loop_pid(state),
        problem="" if deploy and os.path.isdir(os.path.join(deploy, ".git")) else
        "the upgrade supervisor needs a git release checkout (workspace.deploy)")
    lib = library_env()
    if lib:
        # the venv's python (B1) must not load the bundle's libraries: the original path
        for n in ("coordinator", "supervisor", "kilo", "opencode"):
            if n in out:
                out[n].env = {**lib, **(out[n].env or {})}

    r = comps["rojo"]
    # v0.181.353 (D62): with ROKIT_ROOT set (a Windows slot's lanes account: its Rokit home
    # outside the profile) its bin is looked in before ~/.rokit/bin; without it, as before
    rr = os.environ.get("ROKIT_ROOT", "")
    rokit_home = [os.path.join(rr, "bin", "rojo.exe"), os.path.join(rr, "bin", "rojo")] if rr else []
    rojo = find_binary(r.get("path", ""), ["rojo"], rokit_home + [
        "~/.rokit/bin/rojo.exe", "~/.rokit/bin/rojo", "~/.aftman/bin/rojo.exe", "~/.aftman/bin/rojo"])
    rport = int(r.get("port") or 34872)
    project = expand(r.get("project") or "") or game
    if rport == 34872:
        # v0.181.340 (gap audit): a kit game serves on its game.toml [ports] rojo, which the
        # coordinator's Rojo check reads; a port someone set stays
        rport = kit_rojo_port(project) or rport
    out["rojo"] = Spec("rojo", "Rojo", [rojo, "serve", "--port", str(rport), *r["args"]],
                       cwd=project, env=r.get("env") or {}, secrets=r.get("secrets") or [],
                       health=lambda: rojo_health(rport), port=rport,
                       owner_pid=lambda: port_owner_pid(rport),
                       port_guard=lambda own=None: rojo_port_check(rport, own),
                       problem="" if rojo else "rojo was not found; set its path in Settings")

    labels = {"blender": "Blender (blender-mcp add-on)", "acestep-music": "ACE-Step music",
              "stable-audio": "Stable Audio", "kokoro-tts": "Kokoro speech",
              "chatterbox-tts": "Chatterbox speech"}
    for name in SERVICE_COMPONENTS:
        c = comps.get(name) or {}
        prog = expand(c.get("path") or "")
        sport = int(c.get("port") or 0)
        # blender: no health check (its socket opens only after "Connect" in Blender), so a
        # started Blender is never restarted as unhealthy; the others answer on their port
        health = (lambda p=sport: _port_health(p)) if sport and name != "blender" else None
        out[name] = Spec(name, labels[name], [prog, *c.get("args", [])],
                         cwd=expand(c.get("cwd") or ""), env=c.get("env") or {},
                         secrets=c.get("secrets") or [], health=health, port=sport,
                         # a Blender already listening on its add-on port is adopted, never
                         # started twice (2026-10-28: Blender ran outside the client)
                         owner_pid=(lambda p=sport: port_owner_pid(p)) if sport else None,
                         problem="" if prog and os.path.isfile(prog) else
                         f"set the program path for {labels[name]} in Settings")
    return out


RETIRED_MEDIA = ("acestep-music", "stable-audio", "kokoro-tts", "chatterbox-tts")


def _port_health(port: int) -> tuple:
    return (True, f"port {port} is open") if port_open(port) else (False, f"port {port} is closed")


# --------------------------------------------------------------------------- MCP + services report

def mcp_report(cfg: dict, global_path: Optional[str] = None, port_fn=None) -> list[dict]:
    """The MCP servers Kilo can see for this workstation's project (kilo.jsonc over the global
    Kilo config) and whether each looks available: a command's binary exists, a URL's host
    accepts a connection. Not a handshake (service_map documents the assumptions)."""
    path = kilo_config_path(cfg)
    servers = SM.merged_mcp(project_path=path if path and os.path.isfile(path) else "",
                            global_path=global_path)
    from concurrent.futures import ThreadPoolExecutor
    names = list(servers)
    if not names:
        return []
    fn = port_fn or SM.port_open
    with ThreadPoolExecutor(max_workers=min(8, len(names))) as ex:
        return list(ex.map(lambda n: SM.probe_server(n, servers[n], port_fn=fn), names))


def services_report(cfg: dict, mcp_rows: list[dict], comp_states: dict,
                    port_fn=None, http_fn=None) -> list[dict]:
    """The registry as this client sees it: every catalog service with its status, who provides
    it (a client component when one exists here, else external / backend), and whether that
    component is switched on. `comp_states`: {component: {"state", "enabled"}}."""
    rows = {r["name"]: r for r in mcp_rows}
    ov = {}
    out = []
    for name, svc in SM.SERVICES.items():
        ok, detail = SM.check_service(svc, rows, ov, port_fn or SM.port_open, http_fn)
        comp = comp_states.get(svc.component) if svc.component else None
        provider = "client" if comp is not None else ("backend" if svc.provider == "backend"
                                                      else "external")
        out.append({"name": name, "label": svc.label, "kind": svc.kind, "check": svc.check,
                    "provider": provider, "component": svc.component if comp is not None else "",
                    "enabled": bool(comp.get("enabled")) if comp is not None else None,
                    "component_state": (comp or {}).get("state") if comp is not None else None,
                    "needed_by": SM.needed_by(name),
                    "status": "up" if ok is True else "down" if ok is False else "unknown",
                    "detail": str(detail)[:200], "note": svc.note})
    return out


def _hb_health(state: str) -> tuple[bool, str]:
    """Coordinator health: a fresh heartbeat (< 90 s) whose process still exists.
    After a force-stop the dead coordinator's last heartbeat stays fresh for up to
    90 s; checking its pid keeps a restarted client from adopting it as "started
    outside the client" instead of launching a new one. A heartbeat without a pid
    (older coordinators) is judged by age alone."""
    age = heartbeat_age(state)
    if age is None:
        return False, "no heartbeat yet"
    pid = _heartbeat_raw_pid(state)
    if pid and not pid_alive(pid):
        return False, f"heartbeat {int(age)} s ago, but its process (pid {pid}) has ended"
    busy = _heartbeat_busy(state)
    return age < 90, f"heartbeat {int(age)} s ago" + (f"; busy: {busy}" if busy else "")


HEARTBEAT_FRESH_S = 600.0        # as the command line's own guard: an older one says nothing


def _plain_version(v) -> str:
    return str(v or "").strip().lstrip("vV")


def heartbeat_version(state_dir: str) -> str:
    """The Foundry release the running coordinator wrote into its heartbeat ('' when there is
    no heartbeat, it names none, it is older than HEARTBEAT_FRESH_S, or its process has
    ended)."""
    p = Path(expand(state_dir)) / "coordinator.heartbeat"
    try:
        hb = json.loads(_plat.read_shared(str(p)))
        if not isinstance(hb, dict) or \
                time.time() - float(hb.get("ts") or 0) >= HEARTBEAT_FRESH_S:
            return ""
        pid = int(hb.get("pid") or 0)
    except (OSError, ValueError, TypeError):
        return ""
    if not pid or not pid_alive(pid):
        return ""
    v = hb.get("release") or hb.get("version")
    return _plain_version(v) if isinstance(v, str) else ""


def other_version(cfg: dict) -> dict:
    """v0.181.391: the coordinator that runs is another release than the tree it starts from
    holds now (the client took up a coordinator that was running already, after the checkout
    moved). {} when they are the same or one of them cannot be told."""
    state = str((cfg.get("client") or {}).get("state_dir") or "")
    if not state:
        return {}
    try:
        running, checkout = heartbeat_version(state), _plain_version(launch_version(cfg))
    except Exception:                                             # noqa: BLE001
        return {}
    if not running or not checkout or running == checkout:
        return {}
    return {"running": running, "checkout": checkout,
            "text": f"It runs v{running}; the checkout it starts from holds v{checkout}. "
                    "That code runs only after a restart."}


def _heartbeat_busy(state_dir: str) -> str:
    """The long step the coordinator's keep-alive beat names ("verify au/GF-GATE1, 4 min")."""
    p = Path(expand(state_dir)) / "coordinator.heartbeat"
    try:
        hb = json.loads(_plat.read_shared(str(p)))
    except (OSError, ValueError):
        return ""
    if not isinstance(hb, dict):
        return ""
    if not hb.get("busy"):
        # 0.147.0: verify / closeout checks run in the background; name them
        checks = [str(c)[:60] for c in (hb.get("checks") or []) if c][:3]
        return ("checks: " + ", ".join(checks)) if checks else ""
    mins = int(hb.get("busy_s") or 0) // 60
    return f"{str(hb['busy'])[:80]}, {mins} min"


def _heartbeat_raw_pid(state_dir: str) -> Optional[int]:
    """The pid written in the coordinator's heartbeat, alive or not."""
    p = Path(expand(state_dir)) / "coordinator.heartbeat"
    try:
        return int(json.loads(_plat.read_shared(str(p))).get("pid") or 0) or None
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def supervisor_loop_pid(state_dir: str) -> Optional[int]:
    """The running upgrade-supervisor loop for this coordinator state, from its loop file."""
    from foundry_coordinator.supervisor import loop_pid
    return loop_pid(expand(state_dir))


def supervisor_health(state_dir: str) -> tuple[bool, str]:
    pid = supervisor_loop_pid(state_dir)
    return (True, f"loop pid {pid}") if pid else (False, "no supervisor loop is running")


def heartbeat_pid(state_dir: str) -> Optional[int]:
    """The pid in the coordinator's heartbeat, if that process is alive."""
    pid = _heartbeat_raw_pid(state_dir)
    return pid if pid and pid_alive(pid) else None


_pw_cache: dict = {"at": 0.0, "v": ""}


def kilo_password() -> str:
    """The Kilo server password from the secret store (re-read at most every 30 s)."""
    now = time.monotonic()
    if now - _pw_cache["at"] > 30:
        try:
            _pw_cache.update(at=now, v=secrets.get("KILO_SERVER_PASSWORD") or "")
        except Exception:                                        # noqa: BLE001
            _pw_cache.update(at=now, v="")
    return _pw_cache["v"]


def opencode_password() -> str:
    try:
        return secrets.get("OPENCODE_SERVER_PASSWORD") or ""
    except Exception:                                            # noqa: BLE001
        return ""


def opencode_health(port: int) -> tuple:
    """OpenCode answers GET /api/info (2.x) or GET /global/health (1.x), Basic auth user
    `opencode`. Like kilo_health: closed port, wrong password and a wedged server apart."""
    if not port_open(port):
        return False, f"port {port} is closed"
    auth = basic_auth(opencode_password(), username="opencode")
    code, body, err = get_json(f"http://127.0.0.1:{port}/api/info", auth, 3)
    if code == 200:
        return True, f"port {port}, OpenCode {(body or {}).get('version') or '2.x'}"
    if code in (401, 403):
        kilo = _kilo_on_port(port)
        if kilo:
            return False, kilo
        return False, f"port {port} is open but rejects the OpenCode server password (HTTP {code})"
    code1, body1, err1 = get_json(f"http://127.0.0.1:{port}/global/health", auth, 3)
    if code1 == 200:
        return True, f"port {port}, OpenCode {(body1 or {}).get('version') or '1.x'}"
    if code1 in (401, 403):
        kilo = _kilo_on_port(port)
        if kilo:
            return False, kilo
        return False, f"port {port} is open but rejects the OpenCode server password (HTTP {code1})"
    if code == 0 and code1 == 0:
        return False, f"port {port} is open but OpenCode does not answer ({err or err1})"
    return False, f"port {port} is open but /api/info returned HTTP {code} and /global/health "                   f"HTTP {code1}"


def _kilo_on_port(port: int) -> str:
    """v0.181.298: '' unless a Kilo server answers on `port` (with Kilo's password, user
    kilo); then why the OpenCode server cannot have it. `kilo daemon` / `kilo console` with
    --port 0 take the first free port of 4097-4116; 4097 was OpenCode's default until
    v0.181.303 (now 4120) and is still the port of setups made before."""
    try:
        auth = basic_auth(kilo_password(), username="kilo")
    except Exception:                                            # noqa: BLE001
        return ""
    code, body, _ = get_json(f"http://127.0.0.1:{port}/global/health", auth, 3)
    if code != 200:
        return ""
    ver = (body or {}).get("version") if isinstance(body, dict) else ""
    return (f"port {port} is taken by a Kilo server{f' {ver}' if ver else ''}, not OpenCode "
            f"(a Kilo daemon, Kilo console or the VS Code extension started with --port 0 scans "
            f"4097-4116): stop it, or give the OpenCode server another port in Settings")


def kilo_health(port: int) -> tuple:
    """Kilo answers GET /config (HTTP basic auth, user kilo). Telling a closed port, a wrong
    password and a wedged server apart is the point: a bare TCP connect says none of it."""
    if not port_open(port):
        return False, f"port {port} is closed"
    code, _body, err = get_json(f"http://127.0.0.1:{port}/config", basic_auth(kilo_password()), 3)
    if code == 200:
        return True, f"port {port}, /config ok"
    if code in (401, 403):
        return False, f"port {port} is open but rejects the Kilo server password (HTTP {code})"
    if code == 0:
        return False, f"port {port} is open but /config does not answer ({err})"
    return False, f"port {port} is open but /config returned HTTP {code}"


def rojo_health(port: int) -> tuple:
    """Rojo answers GET /api/rojo with its session id, project name and version. The session
    id changes whenever Rojo restarts: Studio's plugin must then be reconnected by hand."""
    if not port_open(port):
        return False, f"port {port} is closed"
    code, body, err = get_json(f"http://127.0.0.1:{port}/api/rojo", None, 3)
    if code == 200 and not isinstance(body, dict):
        # Rojo 7 answers with msgpack, not JSON: decode it when the library is there,
        # otherwise a 200 is healthy with an unknown session id
        body = _rojo_msgpack(port)
    if code == 200:
        body = body if isinstance(body, dict) else {}
        sid = str(body.get("sessionId") or "")
        info = {"sessionId": sid, "projectName": body.get("projectName") or "",
                "serverVersion": body.get("serverVersion") or ""}
        name = f" {info['projectName']}" if info["projectName"] else ""
        return True, f"port {port},{name} session {sid[:8]}", info
    if code == 0:
        return False, f"port {port} is open but /api/rojo does not answer ({err})"
    return False, f"port {port} is open but /api/rojo returned HTTP {code or err}"


_GONE = object()        # v0.181.354 (C354-3): _proc_words' answer for a process that has ended


def _proc_words(ps, pid: int) -> tuple:
    """(name, user or None) of a process; user None when this account cannot read its owner.
    v0.181.354 (D62, C354-3): (_GONE, None) when the process has ended (psutil.NoSuchProcess,
    also when it ends between the reads): a listener that just went is not another account's."""
    nsp = getattr(ps, "NoSuchProcess", None)
    gone = (lambda e: isinstance(nsp, type) and isinstance(e, nsp))
    try:
        proc = ps.Process(pid)
    except Exception as e:                                       # noqa: BLE001 (gone, denied)
        return (_GONE, None) if gone(e) else ("?", None)
    try:
        name = str(proc.name() or "?")
    except Exception as e:                                       # noqa: BLE001
        if gone(e):
            return _GONE, None
        name = "?"
    try:
        user = str(proc.username() or "") or None
    except Exception as e:                                       # noqa: BLE001 (AccessDenied)
        if gone(e):
            return _GONE, None
        user = None
    return name, user


def rojo_port_check(port: int, own_pid: Optional[int] = None, ps=None,
                    sleep: Callable[[float], None] = time.sleep, _retry: bool = True) -> tuple:
    """v0.181.354 (D62, D65/B-12): who listens on Rojo's port, on any address (127.0.0.1, ::1,
    0.0.0.0: Studio's plugin asks for localhost). Rojo has no sign-in, so a process of another
    account listening there would serve its own tree into the owner's Studio (and read what the
    plugin sends). Returns (verdict, detail):
    - ("free", "") nobody listens (yet);
    - ("ours", "") every listener is own_pid or one of its children (a Rokit shim starts the
      real rojo as its child);
    - ("account", detail) a listener of this account that is not own_pid's (before a start,
      own_pid None: a Rojo started outside the client, adopted as before);
    - ("other", detail) a listener of another account, or one whose owner this account cannot
      read (SYSTEM, an elevated process): never adopted, and ours is stopped beside it;
    - ("unknown", detail) psutil is missing or the listeners could not be read: the caller
      warns and goes on (a workstation or a Linux setup is never blocked by this check).
    detail names the pid, the process name and its account.
    v0.181.354 (C354-3): a listener whose process has ended by the time it is read (a Rojo that
    just restarted) makes the whole check run once more after a short pause; on that second
    read a listener whose process has ended is gone (left out). When every listener left on the
    second read has ended, the verdict is "unknown" (warned, never a refusal)."""
    if ps is None:
        try:
            import psutil as ps
        except ImportError:
            return "unknown", ("psutil is not installed, so who listens on Rojo's port "
                               f"{port} is not checked")
    try:
        listen = getattr(ps, "CONN_LISTEN", "LISTEN")
        pids = sorted({c.pid for c in ps.net_connections(kind="tcp")
                       if c.status == listen and c.laddr and c.laddr.port == port},
                      key=lambda x: (x is None, x or 0))
    except Exception as e:                                       # noqa: BLE001 (AccessDenied)
        return "unknown", f"the listeners on port {port} could not be read ({type(e).__name__})"
    if not pids:
        return "free", ""
    if None in pids:
        return "unknown", (f"a listener on port {port} belongs to a process this account "
                           "cannot see")
    ours = set()
    if own_pid:
        ours.add(int(own_pid))
        try:
            ours |= {c.pid for c in ps.Process(int(own_pid)).children(recursive=True)}
        except Exception:                                        # noqa: BLE001 (it ended)
            pass
    try:
        me = str(ps.Process().username() or "")
    except Exception:                                            # noqa: BLE001
        me = ""
    if not me:
        return "unknown", "this account's own name could not be read"
    mine, ended, live = [], [], 0
    for pid in pids:
        if pid in ours:
            live += 1
            continue
        name, user = _proc_words(ps, pid)
        if name is _GONE:
            if _retry:                                           # it may have just restarted
                sleep(0.5)
                return _ROJO_PORT_CHECK(port, own_pid, ps=ps, sleep=sleep, _retry=False)
            ended.append(pid)
            continue
        live += 1
        if user is None or user.lower() != me.lower():
            who = (f"of the account {user}" if user else
                   "of another account (its owner cannot be read by this account)")
            return "other", f"pid {pid} ({name[:60]}) {who}"[:200]
        mine.append(f"pid {pid} ({name[:60]}) of this account")
    if not live:
        return "unknown", (f"the listener(s) on port {port} (pid "
                           f"{', '.join(str(p) for p in ended[:5])}) ended while they were "
                           "read")[:200]
    if mine:
        return "account", ", ".join(mine)[:200]
    return "ours", ""


# the retry calls the real check, never a stand-in a test put in the module's name
_ROJO_PORT_CHECK = rojo_port_check


def _rojo_msgpack(port: int) -> dict:
    try:
        import urllib.request
        import msgpack
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/rojo", timeout=3) as r:
            raw = r.read()
        out = msgpack.unpackb(raw, raw=False)
        return out if isinstance(out, dict) else {}
    except Exception:                                            # noqa: BLE001
        return {}


def project_ids(profiles: str) -> list[str]:
    """Project ids found in the coordinator profiles folder (<dir>/<project>/project.toml)."""
    import tomllib
    out = []
    root = Path(expand(profiles)) if profiles else None
    if not root or not root.is_dir():
        return out
    for d in sorted(root.iterdir()):
        f = d / "project.toml"
        if f.is_file():
            try:
                out.append(str(tomllib.loads(f.read_text(encoding="utf-8")).get("id") or d.name))
            except (OSError, ValueError):
                out.append(d.name)
    return out


def kilo_config_path(cfg: dict, project: str = "") -> str:
    """kilo.jsonc of the default project, or of `project` when this install holds several
    ([workspace.projects.<id>], foundry_client/workstation.py)."""
    from .config import project_workspace
    ws = project_workspace(cfg, project)
    return expand(ws.get("kilo_config") or "") or (
        os.path.join(expand(ws["game"]), "kilo.jsonc") if ws.get("game") else "")


_ENV_REF = re.compile(r"\{env:([A-Za-z_][A-Za-z0-9_]*)\}")


# what the coordinator and the training import read when a profile names no variable
_COORDINATOR_KEYS = ("FOUNDRY_COORDINATOR_KEY", "FOUNDRY_TRAINING_KEY", "KILO_SERVER_PASSWORD",
                     "OPENCODE_SERVER_PASSWORD")
# an entry of the media adapter in a Kilo or OpenCode config: it reads FOUNDRY_KEY from the
# environment it inherits, so no {env:...} names it
ADAPTER_MARKERS = ("foundry_media_mcp", "foundry-media")


def keys_from_the_user(cfg: dict, name: str) -> set:
    """The keys a component may still take from this user's own variables, by name, beside the
    secrets it declares (v0.181.398). Never the Owner agent's, which is for a program the owner
    starts.

    Kilo and OpenCode: their own (KILO_..., OPENCODE_...), those their config files name as
    {env:NAME}, in the projects and in the user's own folder, and FOUNDRY_KEY when one of these
    files has the media adapter. The coordinator and the upgrade supervisor: those the
    coordinator declares, those the project profiles name, and its defaults."""
    from foundry_automation import owner_agent as OA
    comps = cfg.get("components") or {}
    if name in ("coordinator", "supervisor"):
        out = {*_COORDINATOR_KEYS, *((comps.get("coordinator") or {}).get("secrets") or [])}
        root = expand((cfg.get("workspace") or {}).get("profiles") or "")
        for f in (sorted(Path(root).glob("*/project.toml")) if root else []):
            out |= KEYS.named(_toml(f))
        return KEYS.but(out, OA.KEY_ENV, OA.CHAT_KEY_ENV)
    if name not in ("kilo", "opencode"):
        return set()
    env = {**os.environ, **((comps.get(name) or {}).get("env") or {})}
    files = [OA.config_dir(name, env) / f for f in OA.FILES[name]]
    pre = name.upper()
    if env.get(f"{pre}_CONFIG"):
        files.append(Path(expand(env[f"{pre}_CONFIG"])))
    if env.get(f"{pre}_CONFIG_DIR"):
        files += [Path(expand(env[f"{pre}_CONFIG_DIR"])) / f for f in OA.FILES[name]]
    for pid in ["", *((cfg.get("workspace") or {}).get("projects") or {})]:
        try:
            kilo = kilo_config_path(cfg, pid)
        except Exception:                                         # noqa: BLE001
            continue
        if kilo:
            here = Path(kilo).parent
            files += [Path(kilo)] + [d / f for d in (here, here / f".{name}") for f in OA.FILES[name]]
    out = {k for k in os.environ if k.upper().startswith(name.upper() + "_")}
    texts = [str(env.get(f"{pre}_CONFIG_CONTENT") or "")]
    for f in files:
        try:
            texts.append(f.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
    for text in texts:
        out |= set(_ENV_REF.findall(text))
        if any(m in text.lower() for m in ADAPTER_MARKERS):
            out.add("FOUNDRY_KEY")
    return KEYS.but(out, OA.KEY_ENV, OA.CHAT_KEY_ENV)


def _toml(f: Path) -> dict:
    import tomllib
    try:
        return tomllib.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _q(x: str) -> str:
    return f'"{x}"' if (" " in x and not x.startswith('"')) else x
