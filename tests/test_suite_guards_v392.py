"""v0.181.392: seven more places of the machine the suite runs on that no test may reach, each
with a test that fails when its guard is gone (tests/conftest.py).

The two that hold secrets come first: the Foundry Client's secret store, and the user's own
ssh keys. Then the coordinator's Studio MCP servers, the folder of the game's studio.lock, the
Blender drop-ins, the endpoints a project asks (Rojo among them), and the router's data folder.

A test here never reaches the real thing when its guard is missing: it asks the guard first,
or puts a stand-in where the real thing would be called."""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

TESTS = Path(__file__).resolve().parent
GUARDS = ("_no_real_secret_store", "_no_real_ssh_keys", "_no_real_folders_or_launchers",
          "_no_probe_of_live_endpoints")
PLACES = ("FOUNDRY_DATA_DIR", "FOUNDRY_BLENDER_DIR", "AU_LOCK_DIR", "GAME_LOCK_DIR")
LAUNCHERS = ("FOUNDRY_MCP_OFFICIAL", "FOUNDRY_MCP_COMMUNITY")
NO_LAUNCHER = [sys.executable, "-c", "raise SystemExit(1)"]
NOT_ASKED = "no live services in tests"


def _under(path, folder) -> bool:
    a = os.path.normcase(os.path.realpath(str(path)))
    b = os.path.normcase(os.path.realpath(str(folder)))
    return a == b or a.startswith(b.rstrip("\\/") + os.sep)


def _never(what: str):
    def called(*a, **kw):
        raise AssertionError(what)
    return called


@pytest.mark.parametrize("name", GUARDS)
def test_each_guard_is_an_autouse_fixture(name, request):
    assert name in request.fixturenames
    text = (TESTS / "conftest.py").read_text(encoding="utf-8")
    at = text.index(f"def {name}(")
    assert "@pytest.fixture(autouse=True)" in text[max(0, at - 60):at], name


# ---- 1. the client's secret store

def _a_keyring_is_there(monkeypatch) -> None:
    """On any machine the real question "is there a keyring?" would now say yes: stand-ins for
    the three modules it imports, whose every call fails the test."""
    kr, backends, fail = (types.ModuleType(n) for n in
                          ("keyring", "keyring.backends", "keyring.backends.fail"))
    fail.Keyring = type("Keyring", (), {})
    backends.fail, kr.backends = fail, backends
    kr.get_keyring = lambda: object()
    kr.get_password = kr.set_password = kr.delete_password = _never(
        "the operating system's keyring was called")
    for mod in (kr, backends, fail):
        monkeypatch.setitem(sys.modules, mod.__name__, mod)


def test_no_test_reaches_the_users_keyring_or_secrets_file(monkeypatch):
    from foundry_client import config as CC
    from foundry_client import secrets as CS
    _a_keyring_is_there(monkeypatch)
    assert CS._os_keyring() is None and CS.store_in_use() == "file"    # the guard, before a call
    where = Path(CS.secrets_file())
    assert where.parent == CC.config_dir() and "run-guards" in str(where)
    users_own = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming") \
        if os.name == "nt" else Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    assert not _under(where, users_own)
    assert not where.exists()                     # an empty folder to begin with
    CS.set_secret("GUARD_392", "v")
    assert CS.get("GUARD_392") == "v" and where.is_file()
    assert json.loads(where.read_text(encoding="utf-8")) == {CS.SERVICE: {"GUARD_392": "v"}}
    # a client.toml that asks for the keyring gets none here, and says so
    CS.configure({"client": {"secret_store": "keyring"}})
    assert CS.store_in_use() == "keyring" and CS.get("GUARD_392") is None
    with pytest.raises(RuntimeError):
        CS.set_secret("GUARD_392", "w")


@pytest.fixture(scope="module")
def a_store_an_earlier_test_left():
    """Set before any test's own guard exists, as a test that called secrets.configure and
    never put it back would leave it."""
    from foundry_client import secrets as CS
    before = dict(CS._mode)
    CS._mode.update(store="keyring", file="/nonexistent/secrets.json")
    yield
    CS._mode.clear()
    CS._mode.update(before)


def test_the_store_starts_every_test_as_auto_with_no_file_named(a_store_an_earlier_test_left, tmp_path):
    from foundry_client import secrets as CS
    assert CS._mode == {"store": "auto", "file": ""}
    CS.configure({"client": {"secret_store": "file", "secrets_file": str(tmp_path / "s.json")}})
    assert CS.secrets_file() == str(tmp_path / "s.json")               # what a test asks for, it gets


def test_a_client_config_folder_of_the_tests_own_is_kept(monkeypatch, tmp_path):
    from foundry_client import config as CC
    from foundry_client import secrets as CS
    monkeypatch.setenv("APPDATA" if os.name == "nt" else "XDG_CONFIG_HOME", str(tmp_path))
    assert _under(CC.config_dir(), tmp_path) and _under(CS.secrets_file(), tmp_path)


def test_taking_the_variable_away_does_not_lead_to_the_users_own_folder(monkeypatch):
    from foundry_client import config as CC
    monkeypatch.delenv("APPDATA" if os.name == "nt" else "XDG_CONFIG_HOME", raising=False)
    assert "run-guards" in str(CC.config_dir())


def test_variables_of_the_starting_shell_that_would_win_are_taken_away(monkeypatch):
    from tests.conftest import _no_winners
    mine = {"SOMEGAME_LOCK_DIR": "x", "FOUNDRY_CLIENT_CONFIG": "x", "FOUNDRY_CLIENT_SECRET_K": "x"}
    for name, value in mine.items():
        monkeypatch.setenv(name, value)
    kept = {name: os.environ[name] for name in PLACES}
    with monkeypatch.context() as m:
        _no_winners(m)
        assert not [name for name in mine if name in os.environ]
        assert {name: os.environ[name] for name in PLACES} == kept     # the guards' own stay


# ---- 2. the user's own ssh keys

def _keys(opts: list) -> list:
    return [opts[i + 1] for i, x in enumerate(opts) if x == "-i"]


def test_no_private_key_of_the_user_is_offered_to_ssh(monkeypatch):
    """Every file is there, so the real options would name Foundry's key and three of the
    user's; the guard leaves Foundry's alone. Only a list is built."""
    from foundry_coordinator import slot_ssh
    with monkeypatch.context() as m:
        m.setattr(os.path, "isfile", lambda p: True)
        opts = slot_ssh.ssh_options("studio@192.0.2.5")
    assert _keys(opts) == [slot_ssh._ssh_path(slot_ssh.key_path())]
    real_ssh = os.path.join(os.path.expanduser("~"), ".ssh")
    assert not [k for k in _keys(opts) if _under(k, real_ssh)]
    assert opts[:4] == ["-o", "BatchMode=yes", "-o", "ConnectTimeout=15"]   # the rest is as it was
    assert "StrictHostKeyChecking=accept-new" in opts


def test_keys_in_a_home_of_the_tests_own_are_offered(monkeypatch, tmp_path):
    from foundry_coordinator import slot_ssh
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id_ed25519").write_text("a key made for this test", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    with monkeypatch.context() as m:
        real = os.path.isfile
        m.setattr(os.path, "isfile", lambda p: True if str(p) == slot_ssh.key_path() else real(p))
        keys = _keys(slot_ssh.ssh_options("studio@192.0.2.5"))
    assert len(keys) == 2 and _under(keys[1], home / ".ssh")


# ---- 3. the coordinator's Studio MCP servers

def test_the_studio_mcp_servers_are_a_program_that_ends_at_once():
    from foundry_coordinator import mcp_stdio as M
    for name in LAUNCHERS:
        assert json.loads(os.environ[name]) == NO_LAUNCHER, name        # nothing else is ever run
    for name, fn in M.SERVERS.items():
        cmd = fn()
        assert cmd == NO_LAUNCHER, name
        assert subprocess.run(cmd, timeout=120).returncode == 1, name


def test_a_test_that_wants_the_real_command_line_takes_the_variable_away(monkeypatch):
    from foundry_coordinator import mcp_stdio as M
    monkeypatch.delenv("FOUNDRY_MCP_COMMUNITY")
    assert M.community_command()[-2:] == ["-y", M.COMMUNITY_PACKAGE]    # built, not run


# ---- 4., 5. and 7.: folders

def test_the_places_are_folders_of_this_test_alone():
    seen = {name: os.environ[name] for name in PLACES}
    for name, path in seen.items():
        assert "run-guards" in path, name
        assert re.fullmatch(r"t\d+", Path(path).parent.name), name      # one folder per test
        assert not os.path.exists(path), name                           # made by what needs it
    assert len({Path(p).parent for p in seen.values()}) == 1
    for name in LAUNCHERS:
        assert json.loads(os.environ[name]) == NO_LAUNCHER, name


@pytest.fixture(scope="module")
def at_module_scope():
    """What a module-scoped fixture finds: it is set up before any per-test guard exists."""
    from foundry_client import config as CC
    from foundry_client import secrets as CS
    from foundry_coordinator import infra, slot_ssh
    from foundry_coordinator.projects.roblox import studio_gate as G
    from foundry_coordinator.projects.roblox.adapter import RobloxGameAdapter
    return {**{name: os.environ.get(name) or "" for name in PLACES + LAUNCHERS},
            "keyring": CS._os_keyring.__qualname__, "config": str(CC.config_dir()),
            "ssh": slot_ssh.ssh_options.__qualname__,
            "endpoint": infra.check_endpoint("not a url"),
            "rojo": (RobloxGameAdapter._rojo_check.__qualname__, G.rojo_answers.__qualname__)}


def test_a_module_fixture_finds_the_guards_too(at_module_scope):
    got = at_module_scope
    for name in PLACES:
        assert "run-guards" in got[name] and Path(got[name]).parent.name == "run", name
    for name in LAUNCHERS:
        assert json.loads(got[name]) == NO_LAUNCHER, name
    assert "_guard_secret_store" in got["keyring"] and "run-guards" in got["config"]
    assert "_guard_ssh_keys" in got["ssh"] and got["endpoint"] == NOT_ASKED
    assert all("_guard_endpoints" in q for q in got["rojo"])


def test_the_studio_lock_is_looked_for_in_the_tests_folder():
    from foundry_coordinator.projects.animaluprising.adapter import AnimalUprisingAdapter as AU
    from foundry_coordinator.projects.roblox import studio_gate as G
    from foundry_coordinator.projects.roblox.adapter import RobloxGameAdapter
    assert AU.LOCK_DEFAULT                           # the game's own scratch folder, by default

    class Stand(AU):
        def __init__(self):                          # noqa: D107  (only the lock's folder is asked)
            self.cfg = {}
    assert Stand()._lock_dir() == os.environ["AU_LOCK_DIR"] != AU.LOCK_DEFAULT

    class Plain(RobloxGameAdapter):
        def __init__(self):                          # noqa: D107
            self.cfg = {"env_prefix": "somegame"}
    assert Plain()._lock_dir() == os.environ["GAME_LOCK_DIR"]
    if G.LOCK_ENV:           # (a runner an earlier test gave --lock-dir reads no variable)
        assert G.lock_dir() in (os.environ["GAME_LOCK_DIR"], os.environ["AU_LOCK_DIR"])
        assert G.studio_lock_path() == os.path.join(G.lock_dir(), "studio.lock")


def test_the_blender_drop_ins_and_their_locks_are_the_tests_own():
    from foundry_coordinator import slot_blender as B
    mine = os.environ["FOUNDRY_BLENDER_DIR"]
    assert "run-guards" in mine
    assert B.wrapper_dir() == mine and _under(B.local_lock_dir(), mine)
    assert not _under(mine, os.path.join(os.path.expanduser("~"), ".foundry-blender"))


def test_the_routers_data_folder_is_the_tests_own(request):
    from foundry_router.config import data_dir
    mine = Path(os.environ["FOUNDRY_DATA_DIR"])
    assert "run-guards" in str(mine) and not mine.exists()             # before an app is made
    request.getfixturevalue("app")
    assert mine.is_dir() and data_dir() == mine                        # the app's folder is there


def test_the_default_folders_of_a_router_are_refused_on_every_system(monkeypatch, tmp_path):
    """v0.181.430: also when the program goes on without them; only naming one is fine."""
    import sqlite3
    from foundry_router.config import ConfigStore, config_path, data_dir
    seen = sys.modules["tests.conftest"]._DEFAULTS_SEEN
    monkeypatch.delenv("FOUNDRY_CONFIG", raising=False)
    monkeypatch.delenv("FOUNDRY_DATA_DIR", raising=False)
    assert config_path() == Path("/config/config.yaml") and not seen
    tries = (lambda: ConfigStore().load(), lambda: open("/config/config.yaml"),
             lambda: sqlite3.connect("/data/x.sqlite"), lambda: os.rename(tmp_path, "/data/x"),
             lambda: os.mkdir(os.path.abspath("/config/x")))
    for one in tries:
        with pytest.raises(PermissionError, match="folders of its own"):
            one()
        assert seen
        seen.clear()                                                   # (else this test fails, as it should)
    try:
        data_dir()                                                     # goes on when the folder is there already
    except PermissionError:
        pass
    assert seen
    seen.clear()
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "config").write_text("x")
    assert not seen


def test_every_way_to_write_a_default_folder_is_seen_and_a_run_from_there_says_why(monkeypatch, tmp_path):
    CT = sys.modules["tests.conftest"]
    root = Path(os.path.abspath("/data"))
    for p in (root.as_uri() + "/x.sqlite", root.as_uri() + "/x?mode=ro", "file:/data/x", "file:///data/x", "file://localhost/data/x",
              "file:///%64ata/data.x", "/config", b"/data/x", root / "x", "//data/x" if os.name != "nt" else "\\\\?\\" + str(root)):
        assert CT._in_defaults(p), p
    for p in ("data/x", "file:data/x", "/database/x", "/configs", tmp_path / "data", (tmp_path / "data").as_uri(), 3, None):
        assert not CT._in_defaults(p), p
    assert CT.inside_the_defaults(SimpleNamespace()) == ""
    cfg = SimpleNamespace(option=SimpleNamespace(basetemp=str(root / "t")))
    with pytest.raises(pytest.UsageError, match="--basetemp lies below /config or /data"):
        CT.pytest_configure(cfg)
    with monkeypatch.context() as m:
        m.setattr("tempfile.tempdir", str(root / "tmp"))
        assert "the temporary folder lies below" in CT.inside_the_defaults(SimpleNamespace())
    assert not CT._DEFAULTS_SEEN


# ---- 6. the endpoints a project asks

def test_an_endpoint_on_a_usual_port_or_on_another_machine_is_not_asked(monkeypatch):
    from foundry_coordinator import infra
    with monkeypatch.context() as m:
        m.setattr(socket, "create_connection", _never("an endpoint was asked"))
        m.setattr(infra.urllib.request, "urlopen", _never("an endpoint was asked"))
        for url in ("http://127.0.0.1:34872/api/rojo", "tcp://localhost:4096",
                    "tcp://127.0.0.1:4100", "http://127.0.0.1:47811/api/status",
                    "http://localhost:11435/", "https://localhost:11436/", "tcp://[::1]:4120",
                    "http://127.0.0.1:8080/health", "tcp://127.0.0.1:9876",
                    "http://localhost/health", "http://192.0.2.7:34872/",
                    "http://rojo.example.com/", "tcp://192.0.2.7:9", "not a url"):
            assert infra.check_endpoint(url) == NOT_ASKED, url


def _usual(port: int) -> bool:
    from tests.conftest import _USUAL_PORTS
    return port in _USUAL_PORTS


def test_a_stand_in_of_the_tests_own_is_asked():
    from foundry_coordinator import infra
    held = []                                        # (kept until the end: no port comes twice)
    while True:
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        held.append(srv)
        port = srv.getsockname()[1]
        if not _usual(port):                         # the system may hand out one of those
            break
    try:
        srv.listen(1)
        assert infra.check_endpoint(f"tcp://127.0.0.1:{port}", timeout=5.0) == ""
        srv.close()
        # the closed port stays reserved (bound, never listening), so no other test process
        # is handed it and answers on it
        dead = socket.socket()
        held.append(dead)
        try:
            dead.bind(("127.0.0.1", port))
        except OSError:                              # taken in between: reserve another
            dead.bind(("127.0.0.1", 0))
            port = dead.getsockname()[1]
        if not _usual(port):
            why = infra.check_endpoint(f"tcp://127.0.0.1:{port}", timeout=2.0)
            assert why and why != NOT_ASKED          # the real answer: refused
    finally:
        for s in held:
            s.close()


class _Answer:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_a_roblox_projects_rojo_is_not_asked_on_its_usual_port(monkeypatch, tmp_path):
    """A project with no port of its own has Rojo's usual one. Neither of the two questions
    opens a connection; with a stand-in of the test's own for urlopen, both ask it."""
    import urllib.request
    from foundry_coordinator.projects.roblox import studio_gate as G
    from foundry_coordinator.projects.roblox.adapter import RobloxGameAdapter
    repo = str(tmp_path)
    assert _usual(G.rojo_port(repo))

    class Stand(RobloxGameAdapter):
        def __init__(self):                          # noqa: D107  (only its folder is asked)
            self.p = SimpleNamespace(workspace=repo)
    with monkeypatch.context() as m:
        m.setattr(socket, "create_connection", _never("Rojo's port was asked"))
        got = Stand()._rojo_check()
        assert got["name"] == "rojo" and got["ok"] is False and NOT_ASKED in got["detail"]
        assert G.rojo_answers(repo) is False
    with monkeypatch.context() as m:
        m.setattr(urllib.request, "urlopen", lambda url, timeout=0: _Answer())
        assert Stand()._rojo_check()["ok"] is True and G.rojo_answers(repo) is True


def test_the_gate_runners_doctor_does_not_ask_rojo_on_its_usual_port(monkeypatch, tmp_path):
    """The third place that asks: for the one run of the doctor, urlopen is a stand-in that
    answers "not reachable"; with a stand-in of the test's own, the doctor runs as it is."""
    import urllib.request
    from tests.conftest import _reals
    from foundry_coordinator.projects.roblox import studio_gate as G
    seen = []

    def doctor(repo, place, **kw):               # in place of the real one: what would it get?
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{G.rojo_port(repo)}/api/rojo", timeout=3)
            seen.append("answered")
        except OSError as e:
            seen.append(str(e))
        return 0
    assert "_guard_endpoints" in G.run_doctor.__qualname__      # the guard, before a call
    monkeypatch.setitem(_reals(), "run_doctor", doctor)
    with monkeypatch.context() as m:
        m.setattr(socket, "create_connection", _never("Rojo's port was asked"))
        assert G.run_doctor(str(tmp_path), None) == 0
    assert seen == [NOT_ASKED]
    assert urllib.request.urlopen is _reals()["urlopen"]                # put back after the run
    with monkeypatch.context() as m:
        m.setattr(urllib.request, "urlopen", lambda url, timeout=0: _Answer())
        assert G.run_doctor(str(tmp_path), None) == 0
    assert seen == [NOT_ASKED, "answered"]
