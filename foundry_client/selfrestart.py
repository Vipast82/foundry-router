"""Restart the Foundry Client in place (Status page "Restart client").

The old client exits without stopping its components, so the new one adopts them ("started
outside the client") and no Kilo session, coordinator or Blender is interrupted.

One owner starts the new client (v0.181.372):
- as the systemd service (Linux, install-service), systemd: the client exits with RESTART_EXIT
  and the unit starts it again. A helper of its own was killed with the unit's other
  processes, and nothing started the client again.
- otherwise a detached helper, which waits until the old client's settings port is free, then
  starts `<python> -m foundry_client run` in the same working directory.

After a self-update the helper also watches the new client: one that does not answer on its port
gets its release put back (the checkout, HELPER), and the old client, once started again,
undoes the rest (selfupdate._verify_client)."""

from __future__ import annotations
import foundry_platform as _plat

import os
import subprocess
import sys
import threading
import time

RESTART_EXIT = 75          # EX_TEMPFAIL: the unit's RestartForceExitStatus
WATCH_S = 90               # how long the client after an update may take to answer

# argv: port, cwd, python, "start" or "service", the update's journal ("" = no update), seconds
HELPER = r"""
import json, os, signal, socket, subprocess, sys, time, urllib.error, urllib.request
port, cwd, exe = int(sys.argv[1]), sys.argv[2], sys.argv[3]
service, journal, wait_s = sys.argv[4] == "service", sys.argv[5], float(sys.argv[6])
# This text runs as its own script (python -c): it cannot see this module's
# imports, so it tests the platform itself (v0.181.263 put _plat here: NameError).
win = sys.platform == "win32"
def free(limit):
    deadline = time.time() + limit
    while time.time() < deadline:
        s = socket.socket()
        try:
            s.settimeout(0.5)
            if s.connect_ex(("127.0.0.1", port)) != 0:
                return
        finally:
            s.close()
        time.sleep(0.5)
def start():
    flags = (0x00000008 | 0x00000200) if win else 0
    return subprocess.Popen([exe, "-m", "foundry_client", "run"], cwd=cwd, creationflags=flags,
                            close_fds=True)
def answers():
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        op.open("http://127.0.0.1:%d/api/status" % port, timeout=3).close()
        return True
    except urllib.error.HTTPError:
        return True                      # it asks for its token: it runs
    except Exception:
        return False
def main_pid():
    r = subprocess.run(["systemctl", "--user", "show", "-p", "MainPID", "--value",
                        "foundry-client.service"], capture_output=True, text=True, timeout=30)
    return int(r.stdout.strip() or 0)
free(60)
p = None if service else start()
if journal:
    end = time.time() + wait_s
    while time.time() < end:
        if answers():
            sys.exit(0)
        time.sleep(1)
    with open(journal, encoding="utf-8") as fh:
        d = json.load(fh)
    job = d.get("job") or {}
    if job.get("phase") != "verifying_client" or not job.get("prior_sha"):
        sys.exit(0)
    if p is not None and p.poll() is None:
        p.kill()
        p.wait(30)
    r = subprocess.run(["git", "-C", cwd, "-c", "advice.detachedHead=false", "checkout", "--quiet",
                        "--force", "--detach", job["prior_sha"]], capture_output=True, text=True,
                       timeout=900, creationflags=0x08000000 if win else 0)
    job["client_failed"] = ("the new client did not answer within %d s" % wait_s) + (
        "" if r.returncode == 0 else "; the checkout could not go back: " + r.stderr.strip()[-300:])
    with open(journal + ".tmp", "w", encoding="utf-8") as fh:
        json.dump(d, fh, indent=1, sort_keys=True)
    os.replace(journal + ".tmp", journal)
    if service:                          # systemd starts it again, now on the old code
        pid = main_pid()
        if pid > 1:
            os.kill(pid, signal.SIGKILL)
    else:
        free(30)
        start()
"""


def spawn_successor(port: int, exe: str = "", cwd: str = "", popen=subprocess.Popen,
                    service: bool = False, journal: str = "") -> int:
    """Start the detached helper; returns its pid."""
    exe = exe or sys.executable
    cwd = cwd or os.getcwd()
    flags = (0x00000008 | 0x00000200) if _plat.is_windows() else 0  # DETACHED | NEW_GROUP
    p = popen([exe, "-c", HELPER, str(int(port)), cwd, exe, "service" if service else "start",
               journal, str(WATCH_S)], cwd=cwd, creationflags=flags, close_fds=True)
    return int(getattr(p, "pid", 0) or 0)


def restart(mgr, cwd: str = "", journal: str = "", delay: float = 1.0) -> int:
    """This client ends and a new one takes over its components. Returns the helper's pid,
    0 when systemd starts the new client and nothing has to be watched."""
    from . import autostart
    service = autostart.is_service()
    pid = 0
    if journal or not service:
        pid = spawn_successor(mgr.cfg["client"]["api_port"], cwd=cwd, service=service,
                              journal=journal)
    exit_soon(mgr, delay=delay, code=RESTART_EXIT if service else 0)
    return pid


def exit_soon(mgr, delay: float = 1.0, _exit=os._exit, code: int = 0) -> threading.Thread:
    """Leave the components running (the successor adopts them) and exit after `delay`
    seconds, so the HTTP answer reaches the page first."""
    mgr.keep_components_on_exit = True

    def go():
        time.sleep(delay)
        try:
            mgr.stop_evt.set()
        finally:
            _exit(code)
    t = threading.Thread(target=go, name="foundry-client-restart", daemon=True)
    t.start()
    return t
