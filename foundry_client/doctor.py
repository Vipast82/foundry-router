"""Doctor: does this workstation look able to run the stack? Every check is read-only and
answers {id, label, status, detail}; status is ok | warn | fail | info (info = optional and
not set up)."""
from __future__ import annotations
import foundry_platform as _plat
from foundry_platform import keys as KEYS
from foundry_platform import winacl

import os
import re
import subprocess
import sys

from . import secrets
from .components import (ADAPTER_MARKERS, keys_from_the_user, kilo_config_path, kilo_health,
                         port_open, project_ids)
from .config import expand
from .probe import NO_WINDOW, port_owner_pid

SCRIPT_EXTS = (".py", ".ps1", ".cmd", ".bat", ".sh")
LAUNCHER_CHECK_TIMEOUT = 30


def _c(id_: str, label: str, status: str, detail: str) -> dict:
    return {"id": id_, "label": label, "status": status, "detail": detail}


def _project_sync_modes(cfg: dict) -> dict:
    """{project id: studio_sync} for every AnimalUprising-adapter project under
    workspace.profiles: project.toml, with the coordinator's cached deployed revision
    (<state_dir>/config/<id>.json, what the router's settings page saved) winning. Only
    files on this PC are read; an unreadable file is skipped."""
    import json
    import tomllib
    from pathlib import Path
    from foundry_automation.studio_sync import mode_of
    out: dict = {}
    raw = str((cfg.get("workspace") or {}).get("profiles") or "").strip()
    if not raw:                         # never the client's own working folder (Path(""))
        return out
    root = Path(expand(raw))
    if not root.is_dir():
        return out
    state = Path(expand((cfg.get("client") or {}).get("state_dir") or ""))
    for d in sorted(root.iterdir()):
        f = d / "project.toml"
        if not f.is_file():
            continue
        try:
            raw = tomllib.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        mod = str((raw.get("adapter") or {}).get("module") or "")
        if "animaluprising" not in mod and "projects.roblox" not in mod:
            continue
        pid = str(raw.get("id") or d.name)
        from foundry_automation.roblox_settings import table as _rb_table
        table = dict(_rb_table(raw))
        try:
            body = json.loads((state / "config" / f"{pid}.json").read_text(encoding="utf-8"))
            doc = (body.get("doc") or {}) if isinstance(body, dict) else {}
            sets = doc.get("settings") or {}
            for tname in ("animaluprising", "roblox"):              # [roblox] wins
                dep = sets.get(tname) or {}
                if isinstance(dep, dict) and "studio_sync" in dep:
                    table["studio_sync"] = dep["studio_sync"]
        except (OSError, ValueError, AttributeError):
            pass
        out[pid] = mode_of(table)
    return out


def _studio_sync_checks(cfg: dict, comps: dict) -> list:
    """Warn (never fail) when the Rojo component disagrees with a project's studio_sync:
    on for a project that does not use Rojo (a process nobody needs), or off for one that
    does (every Studio gate stops as a stale sync)."""
    try:
        modes = _project_sync_modes(cfg)
    except Exception as e:                                        # noqa: BLE001
        return [_c("studio_sync", "Studio sync vs Rojo", "info",
                   f"could not read the projects' studio_sync: {type(e).__name__}: {e}"[:300])]
    if not modes:
        return []
    on = bool((comps.get("rojo") or {}).get("enabled"))
    out = []
    for pid, mode in sorted(modes.items()):
        if mode == "rojo" and not on:
            out.append(_c(f"studio_sync_{pid}", f"Studio sync ({pid})", "warn",
                          f"{pid} syncs Studio with Rojo (studio_sync = rojo) but the Rojo "
                          "component is off here: turn Rojo on, or set the project's "
                          "studio_sync to mcp_push or manual on its settings page"))
        elif mode != "rojo" and on:
            out.append(_c(f"studio_sync_{pid}", f"Studio sync ({pid})", "warn",
                          f"{pid} does not use Rojo (studio_sync = {mode}) but the Rojo "
                          "component is on: harmless, but a Rojo plugin left connected in "
                          "Studio would overwrite pushed code; turn Rojo off"))
        else:
            out.append(_c(f"studio_sync_{pid}", f"Studio sync ({pid})", "ok",
                          f"studio_sync = {mode}; Rojo component "
                          f"{'on' if on else 'off'} (agrees)"))
    return out


def run(mgr) -> dict:
    cfg, checks = mgr.cfg, []
    comps = cfg["components"]
    st = {c["name"]: c for c in mgr.status()["components"]}

    # binaries
    for name, label, names in (("kilo", "Kilo", ["kilo", "kilo.cmd"]), ("rojo", "Rojo", ["rojo"])):
        spec = mgr.procs[name].spec
        want = comps[name]["enabled"]
        exe = spec.argv[0] if spec.argv and spec.argv[0] else ""
        if exe:
            ver = _version(exe)
            checks.append(_c(f"{name}_bin", f"{label} program", "ok", f"{exe}" + (f" ({ver})" if ver else "")))
        else:
            checks.append(_c(f"{name}_bin", f"{label} program", "fail" if want else "info",
                             spec.problem or f"{name} was not found"))
        if name == "kilo" and exe:
            checks.append(_tested_check("kilo", ver))

    # v0.181.298: the OpenCode server program and its version against the tested one
    checks += _opencode_checks(mgr, comps)

    checks += folder_checks(cfg)

    # ports
    ports = [("api", "Settings page port", cfg["client"]["api_port"], None)]
    for n in ("kilo", "rojo"):
        if comps[n]["enabled"]:
            ports.append((n, f"{mgr.procs[n].spec.label} port", mgr.procs[n].spec.port, n))
    for key, label, port, comp in ports:
        if key == "api":
            checks.append(_c("port_api", label, "ok", f"{port} (this page is served from it)"))
        elif comp and st[comp]["state"] in ("running", "starting") or not port_open(port):
            checks.append(_c(f"port_{key}", label, "ok", f"{port}" + (" in use by the component"
                             if port_open(port) else " is free")))
        else:
            pid = port_owner_pid(port)
            checks.append(_c(f"port_{key}", label, "warn",
                             f"{port} is in use by another program" + (f" (pid {pid})" if pid else "")))

    # secrets
    needed = sorted({s for n, c in comps.items() if c["enabled"] for s in c.get("secrets") or []})
    have = secrets.status(needed)
    miss = [n for n in needed if not have.get(n)]
    checks.append(_c("secrets", "Secrets", "fail" if miss else "ok",
                     ("missing: " + ", ".join(miss) + " (Secrets tab)") if miss else
                     (", ".join(needed) + " present") if needed else "none needed"))

    # v0.181.398: keys set as variables of the user that no component gets (names only)
    mine = {k for k in os.environ if KEYS.is_key(k) and not k.startswith("FOUNDRY_CLIENT_SECRET_")}
    for n, c in comps.items():
        if c["enabled"]:
            mine = KEYS.but(mine, *(c.get("secrets") or []), *keys_from_the_user(cfg, n))
    if mine:
        checks.append(_c("user_keys", "Keys of the user", "info",
                         "no component gets " + ", ".join(sorted(mine)) + ". That is right for a key "
                         "of another program; when a component needs one, add the name to its keys "
                         "(Settings) and store the value (Secrets tab)"))

    # Kilo reachability with the password
    if comps["kilo"]["enabled"]:
        ok, why, *_ = kilo_health(comps["kilo"]["port"])
        checks.append(_c("kilo_api", "Kilo server answers", "ok" if ok else "fail", why))

    # kilo.jsonc
    checks += _kilo_config_checks(cfg)

    # profiles
    if comps["coordinator"]["enabled"]:
        ids = project_ids(cfg["workspace"]["profiles"])
        checks.append(_c("profiles", "Coordinator projects", "ok" if ids else "fail",
                         ", ".join(ids) if ids else "no <project>/project.toml under "
                                                    "workspace.profiles"))

    # Rojo plugin
    if comps["rojo"]["enabled"]:
        r = st["rojo"]
        sid = (r.get("info") or {}).get("sessionId")
        alert = next((a for a in mgr.alerts.values() if a["key"] == "rojo_reconnect"), None)
        if r["state"] != "running":
            checks.append(_c("rojo_plugin", "Rojo plugin session", "warn", f"Rojo is {r['state']}"))
        elif alert:
            checks.append(_c("rojo_plugin", "Rojo plugin session", "warn", alert["text"]))
        else:
            checks.append(_c("rojo_plugin", "Rojo plugin session", "ok",
                             f"session {str(sid)[:8]}; the client cannot see whether Studio is "
                             f"connected (click Connect in the plugin after any Rojo restart)"))

    # v0.181.299 (Rojo optional): the Rojo component against each game project's studio_sync
    checks += _studio_sync_checks(cfg, comps)

    # Studio auto-reopen (studio.py)
    studio = getattr(mgr, "studio", None)
    sts = studio.settings() if studio is not None else {}
    if sts.get("auto_reopen"):
        from .studio import validate as studio_validate
        bad = studio_validate(sts)
        checks.append(_c("studio_reopen", "Studio auto-reopen", "fail" if bad else "ok",
                         "; ".join(bad) if bad else
                         f"on: place {sts['place_id']} (window title contains "
                         f"'{sts['title_match']}'), at most {sts['max_per_hour']}/hour"))
    elif studio is not None:
        checks.append(_c("studio_reopen", "Studio auto-reopen", "info",
                         "off: a lost Rojo connection waits for Plugins → Rojo → Connect"))

    # autostart: does the stack come back after a reboot nobody signs in to?
    checks.append(autostart_check())

    # router
    if not mgr.link.state["checked_at"]:
        mgr.link.poll()
    link = mgr.link.snapshot()
    if link["reachable"]:
        checks.append(_c("router", "Foundry router", "warn" if link["warming_up"] else "ok",
                         f"{link['url']} v{link['version']}" +
                         (" (still warming up)" if link["warming_up"] else "")))
    else:
        checks.append(_c("router", "Foundry router", "fail", f"{link['url']}: {link['error']}"))

    return {"checks": checks, "ok": not any(c["status"] == "fail" for c in checks)}


def _tested_check(product: str, version: str) -> dict:
    """A doctor row for TESTED_VERSIONS (warn when older / newer / unknown, never fail)."""
    from foundry_automation.agent_backends import tested_version_check
    st, name, detail = tested_version_check(product, version)
    return _c(name.replace(" ", "_").replace("-", "_"), f"{name} (tested)",
              "ok" if st == "PASS" else "warn", detail)


def _opencode_checks(mgr, comps: dict) -> list:
    """OpenCode, when its component is on: program, tested version, and the port clash with
    a Kilo daemon / console (--port 0 scans 4097-4116)."""
    from foundry_automation.agent_backends import KILO_DAEMON_SCAN
    o = comps.get("opencode") or {}
    if not o.get("enabled"):
        return []
    out = []
    proc = (getattr(mgr, "procs", None) or {}).get("opencode")
    spec = getattr(proc, "spec", None)
    exe = spec.argv[0] if spec is not None and spec.argv and spec.argv[0] else ""
    if exe:
        ver = _version(exe)
        out.append(_c("opencode_bin", "OpenCode program", "ok",
                      f"{exe}" + (f" ({ver})" if ver else "")))
        out.append(_tested_check("opencode", ver))
    else:
        out.append(_c("opencode_bin", "OpenCode program", "fail",
                      (getattr(spec, "problem", "") or "opencode was not found")))
    from .components import opencode_port
    port = opencode_port(comps)
    if isinstance(port, int) and port in KILO_DAEMON_SCAN:
        out.append(_c("opencode_port_range", "OpenCode port and Kilo daemons", "info",
                      f"{port} is inside 4097-4116, the ports a Kilo daemon / Kilo console "
                      f"started with --port 0 scans: one started before the OpenCode server "
                      f"takes the port (the health check then names the Kilo server). A port "
                      f"outside that range avoids it, e.g. 4120, the default since "
                      f"v0.181.303 (a project with its own [automation] opencode_port or "
                      f"client url must match; one without follows this client)"))
    return out


def autostart_check() -> dict:
    from . import autostart
    try:
        m = autostart.mode()
    except Exception as e:                                       # noqa: BLE001
        return _c("autostart", "Autostart", "warn", f"could not read: {type(e).__name__}: {e}")
    status = "ok" if m in ("boot", "boot+logon", "service") else "warn"
    return _c("autostart", "Autostart", status, f"{m}: {autostart.MODE_TEXT.get(m, '')}")


def _version(exe: str) -> str:
    try:
        r = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=8,
                           creationflags=NO_WINDOW)
        return (r.stdout or r.stderr or "").strip().splitlines()[0][:60] if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError, IndexError):
        return ""


def _kilo_config_checks(cfg: dict) -> list:
    from foundry_automation import jsonc
    path = kilo_config_path(cfg)
    if not path:
        return [_c("kilo_config", "kilo.jsonc", "warn", "set the game folder (or workspace.kilo_config)")]
    if not os.path.isfile(path):
        return [_c("kilo_config", "kilo.jsonc", "fail", f"{path} does not exist")]
    try:
        with open(path, encoding="utf-8") as f:
            data = jsonc.parse(f.read())
    except (OSError, ValueError) as e:
        return [_c("kilo_config", "kilo.jsonc", "fail", f"{path} is not valid JSONC: {e}")]
    out = [_c("kilo_config", "kilo.jsonc", "ok", f"{path} parses")]
    out.append(_adapter_check((data or {}).get("mcp") or {}, cfg))
    return out


def _adapter_check(mcp: dict, cfg: dict) -> dict:
    """Kilo starts the Foundry media adapter itself (stdio MCP), so the only thing to verify
    is that its entry in kilo.jsonc is right and can find its key."""
    entry = None
    for name, e in (mcp.items() if isinstance(mcp, dict) else ()):
        blob = " ".join([name, *_argv(e)]).lower()
        if any(m in blob for m in ADAPTER_MARKERS):
            entry = (name, e)
            break
    label = "Media adapter in kilo.jsonc"
    if entry is None:
        return _c("media_adapter", label, "info", "no Foundry media adapter entry (optional; see "
                                                   "docs/MEDIA.md to add one)")
    name, e = entry
    problems = []
    if isinstance(e, dict):
        if e.get("enabled") is False:
            problems.append("the entry is disabled")
        if str(e.get("type") or "local") != "local":
            problems.append(f"type is {e.get('type')!r}, the adapter is a local (stdio) server")
    argv = _argv(e)
    script = next((a for a in argv if a.lower().endswith(".py") and "media" in a.lower()), "")
    launcher = _launcher_script(argv)
    target = script or launcher or (argv[0] if argv else "")
    if not argv:
        problems.append("no command")
    elif target and os.path.isabs(expand(target)) and not os.path.exists(expand(target)):
        problems.append(f"{target} does not exist")
    env = (e.get("environment") or e.get("env") or {}) if isinstance(e, dict) else {}
    key_note, warn = "", ""
    if argv and not problems and not _key_available(argv, env, cfg):
        verdict, note = _launcher_self_check(argv, env, keys_from_the_user(cfg, "kilo"))
        if verdict == "ok":
            key_note = note
        elif verdict == "warn":
            warn = note
        else:
            problems.append(note or (
                "FOUNDRY_KEY is not available to Kilo: put it in the entry's environment, add "
                "FOUNDRY_KEY to the Kilo component's secrets and set it on the Secrets tab, set "
                "it as a user environment variable, or launch the adapter through a script that "
                "loads it"))
    if problems:
        return _c("media_adapter", label, "fail", f"{name}: " + "; ".join(problems))
    if warn:
        return _c("media_adapter", label, "warn", f"{name}: {warn}")
    return _c("media_adapter", label, "ok", f"{name}: {key_note or ' '.join(argv)[:120]}")


def _argv(e) -> list:
    if not isinstance(e, dict):
        return []
    cmd = e.get("command")
    out = [cmd] if isinstance(cmd, str) else list(cmd or [])
    out += list(e.get("args") or [])
    return [str(x) for x in out]


def _key_available(argv: list, env: dict, cfg: dict) -> bool:
    """Kilo spawns the adapter, which inherits Kilo's environment. The key can come from the
    entry's own environment, from the client (a Kilo secret), from the user's environment
    (which the client passes on to a Kilo whose config has the adapter), or from the adapter's
    foundry-media.json."""
    passed = "FOUNDRY_KEY" in keys_from_the_user(cfg, "kilo")
    if env.get("FOUNDRY_KEY") or (passed and os.environ.get("FOUNDRY_KEY")):
        return True
    if "FOUNDRY_KEY" in (cfg["components"]["kilo"].get("secrets") or [])             and secrets.status(["FOUNDRY_KEY"]).get("FOUNDRY_KEY"):
        return True
    if passed and _user_env_has_key():
        return True
    for a in argv:
        f = os.path.join(os.path.dirname(expand(a)), "foundry-media.json")
        if os.path.isabs(expand(a)) and os.path.isfile(f):
            try:
                import json
                if json.load(open(f, encoding="utf-8")).get("api_key"):
                    return True
            except (OSError, ValueError):
                pass
    return False


def _user_env_has_key() -> bool:
    """FOUNDRY_KEY set as a user environment variable (Windows registry; new processes get it
    even when this one started before it was set). Only presence is checked."""
    if not _plat.is_windows():
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
            return bool(winreg.QueryValueEx(k, "FOUNDRY_KEY")[0])
    except OSError:
        return False


def _launcher_script(argv: list) -> str:
    """The script the entry runs (start_media_adapter.ps1, a .cmd/.sh wrapper, the .py adapter)."""
    return next((a for a in argv if a.lower().endswith(SCRIPT_EXTS)), "")


# The launcher sets FOUNDRY_KEY for the adapter itself ($env:FOUNDRY_KEY = ..., export
# FOUNDRY_KEY=..., set FOUNDRY_KEY=..., os.environ["FOUNDRY_KEY"] = ...).
_SETS_KEY = re.compile(r"FOUNDRY_KEY['\"]?\]?\s*=(?!=)", re.I)
_PS_CHECK = re.compile(r"\[switch\]\s*\$Check\b", re.I)


def _launcher_self_check(argv: list, env: dict, keep=()) -> tuple:
    """For an entry whose launcher script provides the key itself, run the launcher's own check
    mode (-Check for a PowerShell script with a [switch]$Check, --check otherwise) and trust its
    exit code. Returns (verdict, note): ok | warn | fail, or ("", "") when the launcher neither
    loads the key nor has a check mode. The launcher's output is never shown: it is the one
    place the key could appear."""
    script = _launcher_script(argv)
    path = expand(script) if script else ""
    if not path or not os.path.isfile(path):
        return "", ""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read(200_000)
    except OSError:
        return "", ""
    base = os.path.basename(path)
    loads = bool(_SETS_KEY.search(text))
    flag = "-Check" if path.lower().endswith(".ps1") and _PS_CHECK.search(text) else (
        "--check" if "--check" in text else "")
    if not flag:
        if loads:
            return "warn", (f"{base} loads FOUNDRY_KEY itself but has no check mode, so the "
                            "Doctor cannot confirm it works")
        return "", ""
    # the environment Kilo would hand it (v0.181.398): `keep` are the keys that reach Kilo
    run_env = {**KEYS.without(keep=keep), **{str(k): str(v) for k, v in (env or {}).items()}}
    try:
        r = subprocess.run([expand(a) for a in argv] + [flag], env=run_env, capture_output=True,
                           text=True, timeout=LAUNCHER_CHECK_TIMEOUT,
                           stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
    except subprocess.TimeoutExpired:
        return "warn", f"{base} {flag} did not finish in {LAUNCHER_CHECK_TIMEOUT}s"
    except OSError as ex:
        return "fail", f"could not run {base} {flag}: {ex.strerror or ex}"
    if r.returncode == 0:
        how = "loads FOUNDRY_KEY itself" if loads else "finds FOUNDRY_KEY"
        return "ok", f"{base} {how}; its {flag} passed"
    return "fail", (f"FOUNDRY_KEY not confirmed: {base} {flag} failed (exit {r.returncode}); "
                    f"run it by hand to see why")


# ---------------------------------------------------------------------------- --platform

# Tools a Foundry machine (junction or lane host) needs, with what each is for. "need" = fail
# when missing; "want" = warn (only some roles use it). docs/DISTRIBUTED_FOUNDRY.md §9.
PLATFORM_TOOLS = (
    ("git", ["git"], "need", "every checkout, worktree and hand-back"),
    ("ssh", ["ssh"], "need", "the slots (and from phase b the lane tunnels)"),
    ("node", ["node"], "need", "Kilo, OpenCode and the Studio MCP servers"),
    ("kilo", ["kilo", "kilo.cmd"], "want", "Kilo Code sessions ([client] kind = \"kilo\")"),
    ("opencode", ["opencode", "opencode.cmd", "opencode.exe"], "want",
     "OpenCode sessions ([client] kind = \"opencode\")"),
    ("rokit", ["rokit"], "want", "the game's toolchain (lune, selene, stylua, wally)"),
    ("lune", ["lune"], "want", "Lune tests"),
)


def platform_checks(which=None, version=None) -> dict:
    """`foundry-client doctor --platform`: what this machine is and which tools it has, without
    a running client. Read-only. {"ok", "facts", "checks"}; ok is False only for a fail."""
    import shutil
    import tempfile
    which = which or shutil.which
    version = version or _version
    facts = _plat.facts()
    checks = [_c("os", "operating system", "info",
                 f"{facts['os']} {facts['release']} ({facts['machine']}), Python {facts['python']}, "
                 f"starts at boot as a {facts['service']}")]
    shell = _plat.job_shell("")[0]
    found = which(shell)
    checks.append(_c("shell", "job shell", "ok" if found else "fail",
                     f"{os.path.basename(shell)} ({found})" if found else
                     f"{shell} was not found: install it (Windows: PowerShell 7, winget install "
                     f"Microsoft.PowerShell; Linux: bash)"))
    for tid, names, level, why in PLATFORM_TOOLS:
        exe = next((which(n) for n in names if which(n)), "")
        if not exe:
            checks.append(_c(tid, tid, "fail" if level == "need" else "warn",
                             f"{tid} was not found on the PATH; it is needed for {why}"))
            continue
        v = version(exe) or (_ssh_version(exe) if tid == "ssh" else "")
        checks.append(_c(tid, tid, "ok", f"{v or 'found'} ({exe})"))
    enc = str(facts.get("preferred_encoding") or "").lower()
    checks.append(_c("encoding", "text encoding",
                     "ok" if enc in ("utf-8", "utf8") else "info",
                     f"the system's default is {facts.get('preferred_encoding')}; Foundry always "
                     f"reads and writes UTF-8 itself" + ("" if enc in ("utf-8", "utf8") else
                     ", but tools started without an encoding may not")))
    try:
        with tempfile.TemporaryDirectory(prefix="fp-") as d:
            with _plat.file_lock(os.path.join(d, "doctor.lock"), timeout=5):
                pass
        checks.append(_c("locks", "file locks", "ok", "an exclusive file lock works here"))
    except Exception as e:                                       # noqa: BLE001
        checks.append(_c("locks", "file locks", "fail",
                         f"a file lock could not be taken: {type(e).__name__}: {e}"[:200]))
    if _plat.is_windows():
        checks.append(_long_paths_check())
    return {"ok": not any(c["status"] == "fail" for c in checks), "facts": facts,
            "checks": checks}


def _ssh_version(exe: str) -> str:
    """ssh has no --version: `ssh -V` prints it on stderr."""
    try:
        r = subprocess.run([exe, "-V"], capture_output=True, text=True, timeout=8,
                           creationflags=NO_WINDOW)
        return ((r.stderr or r.stdout or "").strip().splitlines() or [""])[0][:60]
    except (OSError, subprocess.SubprocessError):
        return ""


def folder_checks(cfg: dict, others=winacl.others_who_write) -> list:
    """Windows (v0.181.372): who may change the code and state this client runs."""
    if not _plat.is_windows():
        return []
    ws = cfg.get("workspace") or {}
    paths = {expand(p) for p in (ws.get("deploy") or "", cfg["client"].get("state_dir") or "",
                                 os.path.dirname(os.path.dirname(sys.executable))) if p}
    bad = {p: who for p in sorted(paths) if os.path.isdir(p) for who in [others(p)] if who}
    if not bad:
        return [_c("folder_rights", "Foundry's folders", "ok",
                   "only this account and administrators may change them")]
    return [_c("folder_rights", "Foundry's folders", "warn",
               "other accounts of this PC may change code or state that runs as you: "
               + "; ".join(f"{p} ({', '.join(who)})" for p, who in bad.items())
               + ". Run install\\workstation.ps1 -Repair (as administrator when it asks)")]


def _long_paths_check() -> dict:
    """Windows: long paths on (track worktrees nest deep; git needs core.longpaths too)."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"SYSTEM\CurrentControlSet\Control\FileSystem") as k:
            on = int(winreg.QueryValueEx(k, "LongPathsEnabled")[0]) == 1
    except OSError:
        on = False
    return _c("long_paths", "long paths", "ok" if on else "warn",
              "Windows long paths are on" if on else
              "Windows long paths are off: deep worktree paths can fail (set LongPathsEnabled = 1 "
              "under HKLM\\SYSTEM\\CurrentControlSet\\Control\\FileSystem, as administrator)")
