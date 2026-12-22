"""v0.181.372: the client as the systemd service, under a real `systemd --user`. Skipped where
there is none (Windows, a plain container)."""

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from foundry_client import autostart
from tests.client.test_client_restart_v372 import OLD_UNIT, free_port
from tests.stand_in import stand_in


def ctl(*args, check=False):
    r = subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=200)
    assert not check or r.returncode == 0, r.stderr
    return r.stdout.strip()


def _systemd() -> bool:
    try:
        return ctl("is-system-running") in ("running", "degraded")
    except (OSError, subprocess.SubprocessError):
        return False


pytestmark = pytest.mark.skipif(not _systemd(), reason="needs systemd --user")
ROOT = Path(__file__).resolve().parents[2]
UNIT = autostart.SERVICE


def main_pid() -> int:
    return int(ctl("show", "-p", "MainPID", "--value", UNIT) or 0)


def until(fn, limit=60.0):
    end = time.time() + limit
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.3)
    raise AssertionError(f"not within {limit} s: " + subprocess.run(
        ["journalctl", "--user", "-u", UNIT, "-n", "60", "--no-pager"], capture_output=True,
        text=True).stdout[-4000:])


def alive(pid) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


@pytest.fixture()
def alone():
    """One at a time: every test worker of this account has the same service."""
    import fcntl
    with open(Path(tempfile.gettempdir()) / f"foundry-client-service-{os.getuid()}.lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


@pytest.fixture()
def unit(tmp_path, alone):
    """The real client as the unit, with a stand-in Rojo as its one component."""
    unit_file = Path.home() / ".config/systemd/user" / UNIT
    if unit_file.exists():
        pytest.skip("this account has a real Foundry Client service")
    conf, port, rport = tmp_path / "conf", free_port(), free_port()
    rojo = tmp_path / "rojo"
    stand_in(rojo, f"""#!{sys.executable}
import http.server, json, os, sys
open({str(tmp_path / 'rojo.pid')!r}, "w").write(str(os.getpid()))
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        b = json.dumps({{"sessionId": "s", "projectName": "g", "serverVersion": "7.4.4"}}).encode()
        self.send_response(200); self.send_header("content-length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def log_message(self, *a): pass
http.server.HTTPServer(("127.0.0.1", {rport}), H).serve_forever()
""")
    (conf / "FoundryClient").mkdir(parents=True)
    # the client looks for its unit under XDG_CONFIG_HOME, which systemd itself was not given here
    unit_file.parent.mkdir(parents=True, exist_ok=True)
    (conf / "systemd").symlink_to(unit_file.parent.parent)
    envs = {"XDG_CONFIG_HOME": str(conf), "PYTHONUNBUFFERED": "1"}
    code = ("import copy, tomli_w; from foundry_client import config as C; d = copy.deepcopy(C.DEFAULTS)\n"
            "for n in C.COMPONENTS: d['components'][n]['enabled'] = False\n"
            f"d['client'].update(api_port={port}, state_dir={str(tmp_path / 'state')!r}, open_settings_on_start=False)\n"
            f"d['components']['rojo'].update(enabled=True, path={str(rojo)!r}, port={rport}, project={str(tmp_path)!r})\n"
            "p = C.config_path(); p.parent.mkdir(parents=True, exist_ok=True); p.write_bytes(tomli_w.dumps(d).encode()); print(p)")
    subprocess.run([sys.executable, "-c", code], cwd=ROOT, env={**os.environ, **envs}, check=True)

    def install(text: str) -> None:
        unit_file.parent.mkdir(parents=True, exist_ok=True)
        text = "\n".join(f"ExecStart={sys.executable} -m foundry_client run --headless" if x.startswith("ExecStart=")
                         else f"WorkingDirectory={ROOT}" if x.startswith("WorkingDirectory=") else x
                         for x in text.splitlines())
        text = text.replace("[Service]\n", "[Service]\n" + "".join(
            f'Environment="{k}={v}"\n' for k, v in envs.items())) + "\n"
        unit_file.write_text(text)
        ctl("daemon-reload", check=True)
        ctl("start", UNIT, check=True)

    def rojo_pid() -> int:
        try:
            pid = int((tmp_path / "rojo.pid").read_text())
        except (OSError, ValueError):
            return 0
        return pid if alive(pid) else 0

    def api(path, method="GET"):
        r = subprocess.run([sys.executable, "-c",
                            "import json, sys; from foundry_client import config, __main__ as M\n"
                            f"print(json.dumps(M._api(config.load(), {path!r}, {method!r}, {{}} if {method!r} == 'POST' else None, timeout=20)))"],
                           cwd=ROOT, env={**os.environ, **envs}, capture_output=True, text=True)
        return json.loads(r.stdout) if r.returncode == 0 else None
    yield install, rojo_pid, api, unit_file
    ctl("stop", UNIT)
    unit_file.unlink(missing_ok=True)
    ctl("daemon-reload")
    ctl("reset-failed", UNIT)


def ready(rojo_pid, api):
    until(lambda: api("/api/status"))
    return until(main_pid), until(rojo_pid)


def test_restart_client_starts_it_again_and_keeps_the_components(unit):
    install, rojo_pid, api, _ = unit
    install(autostart.refreshed(OLD_UNIT))
    first, rojo = ready(rojo_pid, api)
    assert api("/api/client/restart", "POST")["ok"]
    second = until(lambda: main_pid() not in (0, first) and main_pid(), 40)
    until(lambda: api("/api/status"))
    assert ctl("is-active", UNIT) == "active" and second == main_pid()
    assert rojo_pid() == rojo
    # a stop ends the components of the earlier client too
    ctl("stop", UNIT, check=True)
    assert not alive(second) and not alive(rojo)


def test_a_client_that_crashes_comes_back_and_keeps_the_components(unit):
    install, rojo_pid, api, _ = unit
    install(autostart.refreshed(OLD_UNIT))
    first, rojo = ready(rojo_pid, api)
    os.kill(first, signal.SIGKILL)
    until(lambda: main_pid() not in (0, first), 40)
    until(lambda: api("/api/status"))
    assert rojo_pid() == rojo


def test_a_client_started_by_an_older_ones_helper_hands_over_to_systemd(unit):
    """The update from a release before v0.181.372: that client ends with 0 and leaves a helper."""
    install, rojo_pid, api, unit_file = unit
    install(OLD_UNIT)
    first, rojo = ready(rojo_pid, api)
    # the new code renewed the unit at its start (the coordinator does it in a real update)
    assert "KillMode=process" in unit_file.read_text()
    helper = (f"import subprocess, sys, time; time.sleep(3); subprocess.Popen([{sys.executable!r}, "
              f"'-m', 'foundry_client', 'run'], cwd={str(ROOT)!r})")
    # run by systemd too: only from there may a process move into the unit
    pid = subprocess.run(["systemd-run", "--user", "--wait", "--collect", "--pipe", "-q", sys.executable, "-c", f"""
import os, subprocess, sys
env = dict(os.environ)
for kv in open("/proc/{first}/environ", "rb").read().split(b"\\0"):
    if b"=" in kv:
        k, v = kv.split(b"=", 1); env[k.decode()] = v.decode()
no = subprocess.DEVNULL                  # this script's output ends with it, not with the helper
p = subprocess.Popen([sys.executable, "-c", {helper!r}], env=env, stdin=no, stdout=no, stderr=no)
cg = [x[3:].strip() for x in open("/proc/{first}/cgroup") if x.startswith("0::")][0]
with open("/sys/fs/cgroup" + cg + "/cgroup.procs", "w") as f:
    f.write(str(p.pid))
print(p.pid)
"""], capture_output=True, text=True, check=True).stdout
    assert int(pid)
    # the old client's own end: exit code 0. SIGKILL would count as a failure, so stop the unit's
    # main process the way systemd reads as clean
    os.kill(first, signal.SIGHUP)
    second = until(lambda: main_pid() not in (0, first) and main_pid(), 60)
    until(lambda: api("/api/status"))
    assert ctl("is-active", UNIT) == "active" and main_pid() == second and rojo_pid() == rojo
