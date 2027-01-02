"""foundry-client: run the workstation stack with a tray icon and settings page.

  foundry-client run [--headless] [--no-start] [--setup]
                                                   manager + local API + tray (--setup: open
                                                   the Setup wizard; the installers use it)
  foundry-client status                            component states (from the running client)
  foundry-client restart <component> [--force] [--wait]
  foundry-client install-autostart [--at-logon | --at-boot [--user DOMAIN\\name]]
  foundry-client remove-autostart                  removes the sign-in entry and the boot task
  foundry-client install-service | remove-service   systemd --user unit (Linux, headless)
  foundry-client doctor                            checks of this workstation (running client)
  foundry-client doctor --platform [--json]        this machine's OS and tools (no client needed)
  foundry-client apply-kilo-config [--dry-run]     role rules -> kilo.jsonc, then reload Kilo
  foundry-client import-legacy-secrets             one-time: old PowerShell credential files
  foundry-client provision [--plan|--apply|--uninstall] [--components ...]
                                                   the workstation's tools (install/components.toml)
  foundry-client coordinator <args...>             the bundled coordinator CLI
  foundry-client supervisor <args...>              the bundled upgrade supervisor
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser


def _slot_ssh_line(cfg) -> str:
    """The coordinator's Studio-slot ssh state (foundry_coordinator/slot_ssh.py state.json)."""
    from pathlib import Path
    from . import config
    p = Path(config.expand(cfg["client"]["state_dir"])) / "ssh" / "state.json"
    try:
        s = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return f"{'unknown':<10} the coordinator has not registered this PC's ssh key yet"
    age = max(0, int((time.time() - float(s.get("ts") or 0)) / 60))
    if s.get("ok"):
        return (f"{'ok':<10} key {s.get('fingerprint')} registered as {s.get('name')} "
                f"{age} min ago; {s.get('host_keys', 0)} slot host key(s)"
                + (" (a user's key: this user's slots, Foundry's commands only)" if s.get("limited") else "")
                + "".join(f"; {k}: " + {"waiting": "its host allows the key within 5 minutes",
                                        "old_host": "its host must be installed again with a new code"}[v]
                          for k, v in sorted((s.get("access") or {}).items()) if v in ("waiting", "old_host")))
    return f"{'error':<10} {s.get('error', '')} ({age} min ago)"


def _api(cfg, path: str, method: str = "GET", body=None, timeout: float = 10):
    from .api import load_token
    url = f"http://127.0.0.1:{cfg['client']['api_port']}{path}"
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode()
                                 if body is not None else None,
                                 headers={"X-Client-Token": load_token(),
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def _running(cfg) -> bool:
    try:
        _api(cfg, "/api/status", timeout=2)
        return True
    except (urllib.error.URLError, OSError, ValueError):
        return False


def _set_rojo_project(cfg, project: str) -> int:
    """`set-rojo-project <path>` (v0.181.346): components.rojo.project, through the running
    client (its settings follow at once) or, when none runs, in the settings file. Rojo serves
    it from its next (re)start."""
    from . import config
    project = str(project or "").strip()
    if not project or "\n" in project or "\r" in project or not os.path.isabs(project):
        print("set-rojo-project: give an absolute path")
        return 2
    body = {"settings": {"components": {"rojo": {"project": project}}}}
    # the running client, else (only when nothing listens on its port) the settings file: a
    # client that is slow, or refuses this caller's token, must not have its file changed under
    # it (its next save would write its own settings back)
    listening = True
    try:
        _api(cfg, "/api/settings", "PUT", body, timeout=60)
    except urllib.error.HTTPError as e:
        try:
            why = json.loads(e.read() or b"{}").get("error") or str(e)
        except ValueError:
            why = str(e)
        print(f"set-rojo-project: the client refused it: {why}"[:400])
        return 1
    except (urllib.error.URLError, OSError) as e:
        if not isinstance(getattr(e, "reason", e), ConnectionRefusedError):
            print(f"set-rojo-project: the client did not answer ({e})"[:400])
            return 1
        listening = False
    if not listening:
        # the one key, in the file as it is (its other settings are not checked or filled in
        # with defaults here: the client checks them when it starts)
        import tomllib
        import tomli_w
        problems = config.check_input(body["settings"])
        if problems:
            print("set-rojo-project: " + "; ".join(problems)[:400])
            return 1
        p = config.config_path()
        try:
            raw: dict = {}
            if p.is_file():
                with open(p, "rb") as f:
                    raw = tomllib.load(f)
            comps = raw.setdefault("components", {})
            if not isinstance(comps, dict) or not isinstance(comps.setdefault("rojo", {}), dict):
                print(f"set-rojo-project: {p} has no components.rojo table to change")
                return 1
            comps["rojo"]["project"] = project
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_name(p.name + ".rojo.tmp")
            with open(tmp, "wb") as f:
                tomli_w.dump(raw, f)
            os.replace(tmp, p)
        except (OSError, ValueError) as e:
            print(f"set-rojo-project: not saved: {e}"[:400])
            return 1
    print(f"Rojo serves {project} (from its next restart)")
    return 0


def cmd_run(cfg, headless: bool, no_start: bool, setup: bool = False) -> int:
    stopped, going = [], []
    if headless:                            # v0.181.427: first of all. A stop during the start would end
        _on_sigterm(stopped, going)         # this process alone, and leave what an earlier client started
    from . import api, config
    from .manager import Manager
    from .tray import run_tray
    import uvicorn

    port = cfg["client"]["api_port"]
    url = f"http://127.0.0.1:{port}/#t={api.load_token()}"
    first_run = not config.config_path().is_file()
    if setup or first_run:                  # v0.181.300: the Setup wizard (the GUI installer)
        url += "&v=setup"
    if _running(cfg):                       # single instance: show the running one
        webbrowser.open(url)
        return 0
    from . import autostart
    if autostart.hand_to_service():
        return 0
    try:
        autostart.refresh_service()
    except OSError as e:
        print(f"could not renew the systemd unit: {e}", flush=True)
    if first_run:
        cfg["components"]["kilo"]["enabled"] = False      # nothing starts before setup
        cfg["components"]["coordinator"]["enabled"] = False
        cfg["components"]["supervisor"]["enabled"] = False
        config.config_path().parent.mkdir(parents=True, exist_ok=True)
        import tomli_w
        config.config_path().write_bytes(tomli_w.dumps(cfg).encode())
    lane, lane_token = _lane_host(cfg)
    bind = ((cfg.get("lane") or {}).get("listen") or "127.0.0.1") if lane is not None else "127.0.0.1"
    # v0.181.372: the port first. A second client that found it taken only after it had started
    # its components supervised the same stack and ran the same update journal
    sock = _take_port(bind, port)
    if stopped:                             # nothing is started yet; an earlier client's components may run
        if sock is not None:
            sock.close()
        if autostart.is_service():
            autostart.end_the_rest()
        return 0
    if sock is None:
        if _running(cfg):
            webbrowser.open(url)
            return 0
        print(f"port {port} is in use by another program: the client did not start "
              "(client.api_port in the settings file)", flush=True)
        return 1
    mgr = Manager(cfg)
    if not no_start:
        mgr.start_all()
    mgr.start_thread()
    # bound to more than loopback (a slot's container), only the lane routes answer others
    app = api.create_app(mgr, api.load_token(), lane=lane, lane_token=lane_token, bind=bind)
    server = uvicorn.Server(uvicorn.Config(app, host=bind, port=port, log_level="warning"))
    threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True).start()
    if first_run or setup or cfg["client"].get("open_settings_on_start"):
        threading.Timer(1.5, lambda: webbrowser.open(url)).start()
    stop = threading.Event()
    # router relay (client.relay_enabled, default true when a router key is set):
    # the router sees the stack and the operator chat can restart its parts. The only
    # relay start (v0.181.295 removed a second one that called a missing relay.start and
    # logged an AttributeError at every start); a settings save switches it on or off
    # through relay.follow_setting, which starts one only with mgr.relay_stop set here
    from . import relay as _relay
    mgr.relay_stop = stop
    mgr.relay = _relay.start_if_enabled(mgr, cfg, stop)
    # v0.181.344 (D58): the Studio MCP relay (studio.mcp_relay, off by default); a settings
    # save follows it through mcp_relay.follow_setting
    from . import mcp_relay as _mcp_relay
    _mcp_relay.follow_setting(mgr, cfg)
    _mcp_relay.keep(mgr, stop)               # tried again while it is on and not running
    try:
        going.append(1)
        if stopped:                         # it came while the client started
            raise KeyboardInterrupt
        if headless or not run_tray(mgr, url, stop):
            print(f"Foundry Client running headless; settings: http://127.0.0.1:{port}/ "
                  f"(token in {api.token_path()})", flush=True)
            while True:
                time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        server.should_exit = True
        _mcp_relay.shutdown(mgr)
        unit = bool(stopped) and autostart.is_service()
        mgr.shutdown(stop_components=not getattr(mgr, "keep_components_on_exit", False),
                     **({"adopted": True} if unit else {}))
        if unit:
            autostart.end_the_rest()
    return 0


def _take_port(host: str, port: int, wait: float = 20.0):
    """The settings page's port, held from here on; None when another program has it."""
    import socket
    end = time.monotonic() + wait
    while True:
        s = socket.socket()
        # Windows gives a second program the same port unless the first one refuses it; elsewhere
        # the option lets a new client have the port while old connections of it end
        s.setsockopt(socket.SOL_SOCKET, getattr(socket, "SO_EXCLUSIVEADDRUSE", socket.SO_REUSEADDR), 1)
        try:
            s.bind((host, int(port)))
            # held only once it listens: on Linux two sockets with SO_REUSEADDR both bind a port
            # nothing listens on yet, so a second client got it too (seen under systemd)
            s.listen(128)
            return s
        except OSError:
            s.close()
            if time.monotonic() >= end:
                return None
            time.sleep(0.5)


def _on_sigterm(stopped: list, going: list) -> None:
    """`systemctl stop` (and a container's stop): end like Ctrl+C, with the components. Until the
    client is `going` a stop is only noted, so that no start is cut off half done."""
    import signal

    def end(*_):
        stopped.append(1)
        if going and len(stopped) == 1:
            raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, end)


def _windowless_streams() -> None:
    """pythonw / a windowless bundle has no stdout/stderr; uvicorn's logging and print()
    would crash on None. Send them to <config dir>/client.log instead."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    from .config import config_dir
    d = config_dir()
    d.mkdir(parents=True, exist_ok=True)
    log = open(d / "client.log", "a", encoding="utf-8", buffering=1)
    if sys.stdout is None:
        sys.stdout = log
    if sys.stderr is None:
        sys.stderr = log


def _lane_host(cfg) -> tuple:
    """(LaneHost, lane token) when [lane] is on (Distributed Foundry phase b), else (None, "").
    A fresh token at every start, written with the kilo / opencode passwords to
    [lane] secrets_file for the coordinator to read over ssh (never printed)."""
    lc = cfg.get("lane") or {}
    if not lc.get("enabled"):
        return None, ""
    from . import __version__, config, secrets
    from .lane import LaneHost, ensure_secrets
    state = config.expand(cfg["client"]["state_dir"])
    path = config.expand(lc.get("secrets_file") or "") or str(config.config_dir() / "lane.json")
    vals = ensure_secrets(path, {"kilo_password": secrets.get("KILO_SERVER_PASSWORD") or "",
                                 "opencode_password": secrets.get("OPENCODE_SERVER_PASSWORD") or ""})
    return LaneHost(config.expand(lc["root"]), os.path.join(state, "lane"),
                    version=__version__), vals["token"]


def _doctor_platform(as_json: bool) -> int:
    """`doctor --platform`: this machine's OS and tools (docs/DISTRIBUTED_FOUNDRY.md §9)."""
    from . import doctor as D
    d = D.platform_checks()
    if as_json:
        print(json.dumps(d, indent=2))
    else:
        for c in d["checks"]:
            print(f"{c['status'].upper():<5} {c['label']:<20} {c['detail']}")
        print("PLATFORM OK" if d["ok"] else "PLATFORM NOT READY: fix the FAIL lines above")
    return 0 if d["ok"] else 1


def cmd_owner_agent(cfg: dict, a, out=print) -> int:
    """v0.181.383: edits the files itself, so it needs no running client."""
    from foundry_automation import owner_agent as OA
    kinds = [k for k in OA.KINDS if getattr(a, k)] or list(OA.KINDS)
    router = a.router or str(cfg["client"].get("backend_url") or "")
    res = OA.run("remove" if a.remove else "write", kinds, router, a.path, dry_run=a.dry_run)
    for r in res.get("results") or []:
        name = OA.LABEL[r["kind"]]
        if r.get("error"):
            out(f"{name}: {r['error']}")
            if r.get("backup"):
                out(f"  the copy of before: {r['backup']}")
            continue
        verb = ("would change" if a.dry_run else "changed") if r["changed"] else "is already as wanted"
        out(f"{name}: {r['file']} {verb}")
        if r.get("backup"):
            out(f"  backup: {r['backup']}")
        for n in r.get("notes") or []:
            out(f"  note: {n}")
        if a.dry_run and r.get("diff"):
            out(r["diff"].rstrip("\n"))
    if res.get("error") and not res.get("results"):
        out(res["error"])
    if not a.remove and res.get("ok"):
        out(f"The key: set the variable {OA.KEY_ENV} yourself (docs/OWNER.md). It is "
            + ("set" if res.get("key_set") else "not set") + " in this window.")
    return 0 if res.get("ok") else 1


def main(argv=None) -> int:
    _windowless_streams()
    if getattr(sys, "frozen", False) and not __import__("foundry_platform").is_windows():
        # PyInstaller's LD_LIBRARY_PATH is for this bundle only: every program it starts gets
        # the original (components.restore_library_path)
        orig = os.environ.get("LD_LIBRARY_PATH_ORIG")
        if orig:
            os.environ["LD_LIBRARY_PATH"] = orig
        else:
            os.environ.pop("LD_LIBRARY_PATH", None)
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "provision":                   # v0.181.300: standard library only
        from .provision.cli import main as prov_main      # (workstation.sh runs it pre-venv)
        return prov_main(argv[1:])
    if argv and argv[0] == "coordinator":
        from foundry_coordinator.cli import main as coord_main
        return coord_main(argv[1:])
    if argv and argv[0] == "supervisor":
        from foundry_coordinator.supervisor import main as sup_main
        return sup_main(argv[1:])
    if argv and argv[0] == "workstation":                 # LINUX_WORKSTATION_PLAN W3/W4
        from .workstation import main as ws_main
        return ws_main(argv[1:])
    from . import autostart, config, secrets
    ap = argparse.ArgumentParser(prog="foundry-client", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd")
    r = sub.add_parser("run")
    r.add_argument("--headless", action="store_true")
    r.add_argument("--setup", action="store_true", help="open the Setup wizard")
    r.add_argument("--no-start", action="store_true", help="start the manager with nothing running")
    sub.add_parser("status")
    x = sub.add_parser("restart")
    x.add_argument("component", choices=config.COMPONENTS)
    x.add_argument("--force", action="store_true", help="don't wait for a safe point")
    x.add_argument("--wait", action="store_true", help="return once it is running again")
    # v0.181.345 (D49 W2): a Windows slot's checkout stops the client's Rojo for a game that
    # pushes its scripts (studio_sync mcp_push) and starts it for one that serves Rojo
    for verb, what in (("start", "start a component (until the client restarts or it is "
                                 "stopped)"),
                       ("stop", "stop a component (until the client restarts or it is "
                                "started)")):
        y = sub.add_parser(verb, help=what)
        y.add_argument("component", choices=config.COMPONENTS)
    # v0.181.346 (D49 W3): a Windows slot's reseed to another game points the client's Rojo at
    # that game's copy (C:/Foundry/studio-slot/work/<Game>); the next restart of rojo serves it
    rp = sub.add_parser("set-rojo-project",
                        help="the folder (or project file) the client's Rojo serves")
    rp.add_argument("project", help="an absolute path")
    ia = sub.add_parser("install-autostart",
                        help="start the client at sign-in (default) or at boot")
    g = ia.add_mutually_exclusive_group()
    g.add_argument("--at-logon", action="store_true",
                   help="Startup-folder entry: starts when you sign in (default)")
    g.add_argument("--at-boot", action="store_true",
                   help="Windows Task Scheduler task 'At startup, run whether the user is "
                        "logged on or not'; Windows asks for your password itself")
    ia.add_argument("--user", default="",
                    help="account the boot task runs as (default: you, DOMAIN\\name)")
    sub.add_parser("remove-autostart", help="remove the sign-in entry and the boot task")
    sub.add_parser("install-service")
    sub.add_parser("refresh-service", help="renew an installed systemd unit's restart rules")
    sub.add_parser("remove-service")
    dr = sub.add_parser("doctor")
    dr.add_argument("--platform", action="store_true",
                    help="check this machine's OS and tools only (works without a running client)")
    dr.add_argument("--json", action="store_true", help="with --platform: print JSON")
    k = sub.add_parser("apply-kilo-config")
    k.add_argument("--dry-run", action="store_true")
    k.add_argument("--project", default="")
    k.add_argument("--no-reload", action="store_true", help="do not reload Kilo afterwards")
    oa = sub.add_parser("owner-agent",
                        help="write the Owner agent into your own Kilo and OpenCode config "
                             "(docs/OWNER.md); works without a running client")
    oa.add_argument("--dry-run", action="store_true", help="show what would change, write nothing")
    oa.add_argument("--remove", action="store_true", help="take Foundry's own entries out again")
    oa.add_argument("--kilo", action="store_true", help="only Kilo (default: both)")
    oa.add_argument("--opencode", action="store_true", help="only OpenCode (default: both)")
    oa.add_argument("--router", default="", help="the router's address (default: client.backend_url)")
    oa.add_argument("--path", default="", help="the Owner tools' path on the router (default /mcp/owner)")
    sub.add_parser("import-legacy-secrets")
    a = ap.parse_args(argv or ["run"])
    if a.cmd == "doctor" and getattr(a, "platform", False):
        # before the client's config and secret store: a fresh machine has neither yet
        return _doctor_platform(getattr(a, "json", False))
    cfg = config.load()
    secrets.configure(cfg)
    if a.cmd in (None, "run"):
        return cmd_run(cfg, getattr(a, "headless", False), getattr(a, "no_start", False),
                       getattr(a, "setup", False))
    if a.cmd == "status":
        am = autostart.mode()
        print(f"{'Autostart':<20} {am:<10} {autostart.MODE_TEXT.get(am, '')}")
        try:
            st = _api(cfg, "/api/status")
        except (urllib.error.URLError, OSError):
            print("the Foundry Client is not running")
            return 1
        for c in st["components"]:
            print(f"{c['label']:<20} {c['state']:<10} {c['detail']}"
                  + (f"  [restart pending: {c['pending_reason'] or 'queued'}]"
                     if c["pending_restart"] else ""))
        r = st.get("router") or {}
        print(f"{'Foundry router':<20} " + (f"{'reachable':<10} v{r.get('version')}"
              if r.get("reachable") else f"{'unreachable':<10} {r.get('error', '')}"))
        print(f"{'Slot ssh':<20} " + _slot_ssh_line(cfg))
        try:                                              # v0.181.312: the spec check again
            from .specs import text_lines
            sp = _api(cfg, "/api/specs?fresh=true", timeout=60)
            if sp.get("rows"):
                print(f"{'Recommended specs':<20} {sp.get('level')}"
                      + (" (accepted at install)" if sp.get("accepted") else ""))
                for line in text_lines(sp):
                    print("  " + line)
        except Exception:                                 # noqa: BLE001
            print(f"{'Recommended specs':<20} not checked")
        for al in st.get("alerts") or []:
            print(f"! {al['text']}")
        u = st.get("update") or {}
        if u.get("available"):
            print(f"update available: {u['latest']} (installed {u['current']}) {u['url']}")
        return 0 if st["overall"] == "ok" else 1
    if a.cmd == "restart":
        q = "?force=true" if a.force else ""
        try:
            st = _api(cfg, f"/api/components/{a.component}/restart{q}", "POST", {}, timeout=120)
        except (urllib.error.URLError, OSError):
            print("the Foundry Client is not running")
            return 1
        print(f"{st['label']}: {st['state']} {st['detail']}"
              + (f" - {st['result']}" if st.get("result") else ""))
        if str(st.get("result", "")).startswith("failed"):
            return 1
        if a.wait:
            c = st
            for _ in range(600):
                time.sleep(2)
                st = _api(cfg, "/api/status")
                c = next(c for c in st["components"] if c["name"] == a.component)
                if c["state"] == "running" and not c["pending_restart"]:
                    return 0
                if c["restart_result"].startswith("failed"):
                    break
            print(f"{c['label']}: {c['state']} {c['detail']}"
                  + (f" (restart pending: {c['pending_reason']})" if c["pending_restart"] else ""))
            return 1
        return 0
    if a.cmd in ("start", "stop"):
        try:
            st = _api(cfg, f"/api/components/{a.component}/{a.cmd}", "POST", {}, timeout=60)
        except (urllib.error.URLError, OSError):
            print("the Foundry Client is not running")
            return 1
        print(f"{st['label']}: {st['state']} {st['detail']}")
        return 1 if st.get("state") == "error" else 0
    if a.cmd == "set-rojo-project":
        return _set_rojo_project(cfg, a.project)
    if a.cmd == "doctor":
        try:
            d = _api(cfg, "/api/doctor", timeout=60)
        except (urllib.error.URLError, OSError):
            print("the Foundry Client is not running")
            return 1
        for c in d["checks"]:
            print(f"{c['status'].upper():<5} {c['label']:<30} {c['detail']}")
        return 0 if d["ok"] else 1
    if a.cmd == "owner-agent":
        return cmd_owner_agent(cfg, a)
    if a.cmd == "apply-kilo-config":
        try:
            r = _api(cfg, "/api/kilo-config/apply", "POST",
                     {"project": a.project, "dry_run": a.dry_run, "reload": not a.no_reload},
                     timeout=180)
        except urllib.error.HTTPError as e:
            r = json.loads(e.read() or b"{}")
        except (urllib.error.URLError, OSError):
            print("the Foundry Client is not running")
            return 1
        print(json.dumps(r, indent=2))
        return 0 if r.get("ok") else 1
    if a.cmd == "install-service":
        try:
            print(f"systemd unit: {autostart.install_service()}")
        except RuntimeError as e:
            print(e)
            return 2
        return 0
    if a.cmd == "refresh-service":
        print("systemd unit " + ("renewed" if autostart.refresh_service() else "unchanged"))
        return 0
    if a.cmd == "remove-service":
        autostart.remove_service()
        print("systemd unit removed")
        return 0
    if a.cmd == "install-autostart":
        if a.at_boot:
            exe, args, root = autostart.boot_command()
            print(f"Creating the Task Scheduler task {autostart.BOOT_TASK}: at startup, whether "
                  f"or not anyone is signed in, run\n  {exe} {args}\n  in {root}\n"
                  f"Windows now asks for the password of {a.user or autostart.boot_user()} "
                  f"(typed into Windows' own prompt; Foundry never sees or stores it).",
                  flush=True)
            try:
                r = autostart.enable_boot(a.user)
            except RuntimeError as e:
                print(e)
                return 2
            if not r["ok"]:
                print(f"schtasks failed (exit {r['returncode']}). If it said 'Access is denied', "
                      f"run this again from a terminal opened with 'Run as administrator'.")
                return 1
            print(f"autostart: at boot (task {r['task']}, runs as {r['user']}); the sign-in "
                  f"entry was removed")
            return 0
        print(f"autostart: at sign-in ({autostart.enable()})")
        return 0
    if a.cmd == "remove-autostart":
        autostart.disable()
        boot = autostart.disable_boot()
        print("autostart removed (sign-in entry" + (" and boot task)" if boot else ")"))
        return 0
    if a.cmd == "import-legacy-secrets":
        done = secrets.migrate_legacy(config.expand(cfg["client"]["state_dir"]))
        print("imported: " + (", ".join(done) or "nothing found"))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
