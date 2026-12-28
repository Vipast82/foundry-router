"""v0.181.407, install/ntfy.sh: the ntfy container beside the router. The shipped script runs with
stand-ins for docker, curl, ip, id and chown; what it leaves is then read by the router's own code."""
import json
import os
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.stand_in import stand_in
from tests.test_installer_sig_sh_r2a_v358 import BASH, _posix, needs_bash

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "install" / "ntfy.sh"
pytestmark = needs_bash
ROUTER_T, CLIENT_T = "tk_" + "r" * 29, "tk_" + "c" * 29

DOCKER = r'''#!/usr/bin/env bash
echo "$*" >> "$STUB/docker.log"
case "$1" in
  pull) [ -z "${NO_PULL:-}" ] || exit 1 ;;
  inspect) exit 1 ;;
  run) [ -z "${NO_START:-}" ] || exit 1 ;;
  port) echo "8090/tcp -> ${PORT_AT:-$(sed -n 's/^run .* -p \([^ ]*\):8090 .*/\1/p' "$STUB/docker.log" | tail -n 1)}" ;;
  exec) case "$*" in
      *"ntfy access "*) set -- "${@:5}"; [ $# -gt 1 ] && exit 0
         t=$(sed -n "s/.*ntfy access $1 \([^ ]*\) \([a-z-]*\)$/\2 access to topic \1/p" "$STUB/docker.log" | tail -n 1)
         echo "user $1 (role: user, tier: none)"; echo "- ${RIGHT:-$t}" ;;
      *"token add router"*) echo "token tk_rrrrrrrrrrrrrrrrrrrrrrrrrrrrr created for user router, never expires" ;;
      *"token add client"*) echo "token tk_ccccccccccccccccccccccccccccc created for user client, never expires" ;;
      *"user add"*) echo "${!#} $NTFY_PASSWORD" >> "$STUB/users.log" ;;
    esac ;;
esac
'''
# answers as ntfy does: 403 without a sign-in or with a token that only writes, 200 for the phone
CURL = r'''#!/usr/bin/env bash
echo "$*" >> "$STUB/curl.log"
case "$*" in
  *v1/health*) exit 0 ;;
  *"-K -"*) case "$(cat)" in
      'user = "phone:'?*) printf 200 ;;
      'header = "Authorization: Bearer tk_r'*) printf '%s' "${TOKEN_READS:-403}" ;;
      *) printf 401 ;;
    esac ;;
  *"-d  "*) printf '%s' "${ANYBODY_WRITES:-403}" ;;
  *) printf '%s' "${ANYBODY:-403}" ;;
esac
'''


class Machine:
    def __init__(self, tmp: Path):
        self.stub, self.dir = tmp / "stub", tmp / "router"
        self.stub.mkdir()
        (self.dir / "config").mkdir(parents=True)
        (self.dir / "config" / "config.yaml").write_text("a: 1\n")
        for name, text in (("docker", DOCKER), ("curl", CURL),
                           ("id", "#!/usr/bin/env bash\necho 0\n"),
                           ("chown", '#!/usr/bin/env bash\necho "$*" >> "$STUB/chown.log"\n'),
                           ("sleep", "#!/usr/bin/env bash\n"),
                           ("ip", "#!/usr/bin/env bash\necho '192.0.2.1 via 192.168.7.1 dev e0 "
                                  "src 192.168.7.20 uid 0'\n")):
            stand_in(self.stub / name, text)

    def run(self, *args, **env):
        e = {**os.environ, "STUB": _posix(self.stub), **env}
        cmd = f'PATH="$(cd "{_posix(self.stub)}" && pwd):$PATH"; export PATH; bash "{_posix(SCRIPT)}" "$@"'
        return subprocess.run([BASH, "-c", cmd, "x", "--dir", _posix(self.dir), "--yes", *args],
                              capture_output=True, text=True, encoding="utf-8", env=e, timeout=120,
                              stdin=subprocess.DEVNULL)

    def log(self, name):
        f = self.stub / f"{name}.log"
        return f.read_text(encoding="utf-8") if f.is_file() else ""

    @property
    def setup(self):
        return self.dir / "config" / "ntfy-setup.json"


@pytest.fixture()
def m(tmp_path):
    return Machine(tmp_path)


def test_a_first_run_leaves_what_the_page_takes_over(m):
    r = m.run()
    assert r.returncode == 0, r.stdout + r.stderr
    d = json.loads(m.setup.read_text())
    assert d["url"] == "http://192.168.7.20:8090" and d["phone_user"] == "phone"
    assert (d["router_token"], d["client_token"]) == (ROUTER_T, CLIENT_T)
    assert re.fullmatch(r"foundry-[A-Za-z0-9]{20}", d["topic"])
    from foundry_router.ui import alerts_routes as R
    svc = SimpleNamespace(config_store=SimpleNamespace(path=str(m.dir / "config" / "config.yaml")))
    assert R._setup(svc) == d
    from foundry_client.router_watch import _URL
    assert _URL.fullmatch(f"{d['url']}/{d['topic']}")
    # the phone's password: shown once, kept nowhere, and on no command line
    pw = re.search(r"password  (\S+)", r.stdout).group(1)
    assert f"phone {pw}" in m.log("users") and len(pw) == 16
    assert ROUTER_T not in m.log("curl")
    assert pw not in m.log("docker") + m.log("curl") + m.setup.read_text()
    assert not any(pw in f.read_text() for f in (m.dir / "foundry-ntfy").iterdir() if f.is_file())
    if os.name != "nt":
        assert m.setup.stat().st_mode & 0o777 == 0o600


def test_who_may_do_what_and_what_is_open(m):
    assert m.run("--address", "10.1.2.3", "--port", "8123").returncode == 0
    d, topic = m.log("docker"), json.loads(m.setup.read_text())["topic"]
    for who, may in (("router", "write-only"), ("client", "write-only"), ("phone", "read-only")):
        assert f"access {who} {topic} {may}" in d
    run = next(ln for ln in d.splitlines() if ln.startswith("run "))
    assert "-p 10.1.2.3:8123:8090 " in run and run.count("-p ") == 1
    for part in ("--read-only", "--cap-drop ALL", "no-new-privileges", "--user 65534:65534",
                 "--restart unless-stopped"):
        assert part in run
    pins = dict(ln.split("=", 1) for ln in (ROOT / "install" / "pins.env").read_text().splitlines()
                if ln.startswith("NTFY_"))
    assert f"docker.io/binwiederhier/ntfy@{pins['NTFY_DIGEST']} serve" in run
    yml = (m.dir / "foundry-ntfy" / "server.yml").read_text()
    assert 'auth-default-access: "deny-all"' in yml and 'cache-duration: "72h"' in yml
    assert "upstream" not in yml and 'web-root: "disable"' in yml


@pytest.mark.parametrize("addr", ["8.8.8.8", "0.0.0.0", "172.32.0.1", "192.168.1.1 -p 80:80", "::1"])
def test_only_a_home_address_is_taken(m, addr):
    r = m.run("--address", addr)
    assert r.returncode == 1 and "home network" in r.stderr and not m.log("docker")


@pytest.mark.parametrize("env,words", [({"ANYBODY": "200"}, "without a sign-in"),
                                       ({"ANYBODY_WRITES": "200"}, "sign-in write"),
                                       ({"RIGHT": "read-write access to topic x"}, "something else"),
                                       ({"PORT_AT": "0.0.0.0:8090"}, "somewhere else"),
                                       ({"TOKEN_READS": "200"}, "can read"),
                                       ({"NO_START": "1"}, "did not start"),
                                       ({"NO_PULL": "1"}, "nothing changed")])
def test_what_is_not_as_it_should_be_is_not_handed_to_the_router(m, env, words):
    r = m.run(**env)
    assert r.returncode == 1 and words in r.stderr and not m.setup.exists()
    if "NO_PULL" in env:
        assert not (m.dir / "foundry-ntfy").exists() and "rm -f" not in m.log("docker")
    elif "NO_START" not in env:                                     # and does not run on
        assert m.log("docker").splitlines()[-1] == "rm -f foundry-ntfy" and "was stopped" in r.stderr
    assert m.run().returncode == 0 and m.setup.exists()             # the next run starts afresh


def test_a_second_run_keeps_the_topic_and_the_users_and_again_makes_new_ones(m):
    assert m.run().returncode == 0
    first = json.loads(m.setup.read_text())
    m.setup.unlink()                                                # the page has read it
    (m.dir / "foundry-ntfy" / "data" / "user.db").write_text("kept")
    users = m.log("users")
    r = m.run()
    assert r.returncode == 0 and "as they were" in r.stdout and m.log("users") == users
    assert not m.setup.exists() and (m.dir / "foundry-ntfy" / "data" / "user.db").exists()
    assert m.run("--address", "192.168.7.99").returncode == 1        # the phone would not find it
    assert m.run("--again").returncode == 0
    assert json.loads(m.setup.read_text())["topic"] != first["topic"]
    assert not (m.dir / "foundry-ntfy" / "data" / "user.db").exists()


def test_remove_takes_only_its_own_things(m):
    assert m.run().returncode == 0
    mine = m.dir / "foundry-ntfy" / "notes.txt"
    mine.write_text("somebody's")
    assert m.run("--remove").returncode == 0
    assert "rm -f foundry-ntfy" in m.log("docker").splitlines()[-2]
    assert not m.setup.exists() and [f.name for f in (m.dir / "foundry-ntfy").iterdir()] == ["notes.txt"]
    assert (m.dir / "config" / "config.yaml").exists()


def test_it_finds_the_routers_folder_by_itself():
    t = SCRIPT.read_text(encoding="utf-8")
    assert 'DIR="$(dirname "$HERE")"' in t
    assert "\r" not in t and subprocess.run([BASH, "-n", _posix(SCRIPT)]).returncode == 0


@pytest.mark.parametrize("args", [(), ("--remove",), ("--again",)])
def test_a_folder_that_is_not_its_own_is_left_alone(m, args):
    old = m.dir / "foundry-ntfy" / "data"
    old.mkdir(parents=True)
    (old / "user.db").write_text("somebody's")
    (old.parent / "server.yml").write_text("base-url: x\n")
    r = m.run(*args)
    assert r.returncode == 1 and "left as it is" in r.stderr and not m.log("docker")
    assert (old / "user.db").exists() and (old.parent / "server.yml").read_text() == "base-url: x\n"


def test_remove_needs_the_routers_folder(m, tmp_path):
    r = m.run("--dir", _posix(tmp_path), "--remove")
    assert r.returncode == 1 and "--dir" in r.stderr and not m.log("docker")
