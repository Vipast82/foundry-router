"""v0.181.390: no test takes the suite's guards away.

tests/conftest.py keeps every test off this machine's own Foundry with autouse fixtures (no
live Foundry Client, no live coordinator state, no live services, no real client.toml, no real
Kilo or OpenCode config,
no slot clean-up). They patch through the test's own `monkeypatch`, so `monkeypatch.undo()`
inside a test undoes them too, for the rest of that test. A test that wants one of its own
patches gone uses `with monkeypatch.context() as m:` instead."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent
GUARDS = ("_no_live_foundry_client", "_no_live_coordinator_state", "_no_real_kilo_or_opencode_config",
          "_no_live_client_toml", "_no_slot_clean_up", "_no_live_services",
          "_no_real_home_for_the_repo_key", "_no_probe_of_this_machines_ports")


def _undo_calls(path: Path) -> list:
    """Line numbers where a test file takes a monkeypatch's patches away by hand: any
    `<something>.undo()` call, any other use of an `.undo` attribute (handed to a finalizer,
    say), and `getattr(x, "undo")`. A patch of one's own belongs in a `with ... context()`, also
    for a `pytest.MonkeyPatch()` made by hand, so nothing in tests/ needs the word."""
    # utf-8-sig: Python reads a file that starts with a byte order mark, so the check does
    # too; a file that does not parse is not passed over (the suite could not import it)
    tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "undo":
            out.add(node.lineno)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr" \
                and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) \
                and node.args[1].value == "undo":
            out.add(node.lineno)
    return sorted(out)


def test_no_test_calls_monkeypatch_undo():
    found = []
    for path in sorted(TESTS.rglob("*.py")):
        for line in _undo_calls(path):
            if path.name == "conftest.py" and path.parent == TESTS and \
                    "this patcher's own patches" in path.read_text(encoding="utf-8").splitlines()[line - 1]:
                continue                 # the run-wide guard's own patcher, undone at the very end
            found.append(f"{path.relative_to(TESTS).as_posix()}:{line}")
    assert found == [], (
        "monkeypatch.undo() also takes away the suite's guards (tests/conftest.py) for the "
        "rest of the test; use `with monkeypatch.context() as m:` for a patch of your own: "
        + ", ".join(found))


def test_the_check_sees_the_call_it_forbids(tmp_path):
    bad = tmp_path / "test_x.py"
    bad.write_text("def test_a(monkeypatch):\n    monkeypatch.setattr('os.sep', '/')\n"
                   "    monkeypatch.undo()\n\n\ndef test_b(monkeypatch):\n"
                   "    with monkeypatch.context() as m:\n        m.setattr('os.sep', '/')\n",
                   encoding="utf-8")
    assert _undo_calls(bad) == [3]
    more = tmp_path / "test_y.py"
    more.write_text("def test_a(monkeypatch, request):\n    mp = monkeypatch\n    mp.undo()\n"
                    "    request.addfinalizer(monkeypatch.undo)\n    getattr(mp, 'undo')()\n",
                    encoding="utf-8")
    assert _undo_calls(more) == [3, 4, 5]
    marked = tmp_path / "test_z.py"                     # saved with a byte order mark
    marked.write_bytes(b"\xef\xbb\xbf" + bad.read_bytes())
    assert _undo_calls(marked) == [3]
    broken = tmp_path / "test_w.py"
    broken.write_text("def test_a(:\n", encoding="utf-8")
    with pytest.raises(SyntaxError):
        _undo_calls(broken)


def test_the_guards_this_is_about_are_there():
    """Their names, so that this file is looked at when one is renamed or removed."""
    text = (TESTS / "conftest.py").read_text(encoding="utf-8")
    for name in GUARDS:
        assert f"def {name}(" in text, name
        at = text.index(f"def {name}(")
        assert "@pytest.fixture(autouse=True)" in text[max(0, at - 60):at], name


def test_a_guard_is_still_there_after_a_context_of_ones_own(monkeypatch):
    from foundry_automation import agent_backends as AB
    assert AB.client_opencode_port() == 0                   # the guard's answer
    with monkeypatch.context() as m:
        m.setattr(AB, "client_opencode_port", lambda path=None: 7)
        assert AB.client_opencode_port() == 7
    assert AB.client_opencode_port() == 0                   # the guard again, not the real file


def test_the_command_line_does_not_look_at_this_machines_coordinator():
    """With no --state the command line's folder is the guard's empty one: no heartbeat of a
    running coordinator, so its version guard has nothing to compare with."""
    import os
    from types import SimpleNamespace
    from foundry_coordinator import cli
    here = cli._state_dir(SimpleNamespace(state=""))
    real = os.path.abspath(os.path.expanduser("~/.foundry-coordinator"))
    assert os.path.normcase(here) != os.path.normcase(real)
    assert os.path.isdir(here) and os.listdir(here) == []
    assert cli.running_version(here)[0] == ""
    # the other two that fall back to that folder: the slot keys and the Blender runs' journal
    from foundry_coordinator import slot_ssh
    if not slot_ssh._dir:                         # (a coordinator made in this process sets its own)
        assert os.path.normcase(slot_ssh.ssh_dir()) == os.path.normcase(os.path.join(here, "ssh"))
    assert os.path.normcase(os.environ["FOUNDRY_COORD_STATE"]) == os.path.normcase(here)


def _same_folder(a, b) -> bool:
    import os
    return os.path.normcase(os.path.realpath(str(a))) == os.path.normcase(os.path.realpath(str(b)))


def test_the_repo_key_never_goes_to_the_real_home(tmp_path, monkeypatch):
    """The two functions that write the repo key and the pinned host key get an empty folder
    in place of the user's own home, however that home is spelled, and a home of the test's
    own as it is. The real writers never run here: stand-ins take what they would be given."""
    import os
    from foundry_client import workstation as WS
    for name in ("_repo_key", "known_hosts"):                # the guard first: nothing is
        assert type(getattr(WS, name)).__name__ == "_HomeGuard", name   # called without it
    seen = []
    monkeypatch.setattr(WS._repo_key, "real",
                        lambda enr, home: seen.append(("key", home)) or {"kind": "none", "path": ""})
    monkeypatch.setattr(WS.known_hosts, "real",
                        lambda enr, home: seen.append(("hosts", home)) or "")
    enr = {"project": "g", "game": {"id": "g", "clone_url": "https://git.example.com/g.git",
                                    "repo_key": "tok-123"}}
    real_home = os.path.expanduser("~")
    spellings = [real_home, None, "", "~", real_home + os.sep, Path(real_home),
                 os.path.join(real_home, "x", ".."), os.path.relpath(real_home)
                 if os.path.splitdrive(real_home)[0] == os.path.splitdrive(os.getcwd())[0]
                 else real_home]
    if os.name == "nt":
        spellings += [real_home.upper(), real_home.lower(), real_home.replace("\\", "/")]
    for home in spellings:
        seen.clear()
        WS.repo_access(enr, home)
        assert [k for k, _ in seen] == ["key", "hosts"], home
        for _, got in seen:
            assert not _same_folder(got, real_home), home
            assert os.path.isdir(got) and os.listdir(got) == [], home
    seen.clear()
    WS.repo_access(enr, str(tmp_path))                       # a home of the test's own: kept
    assert seen == [("key", str(tmp_path)), ("hosts", str(tmp_path))]
    inside = tmp_path / "home"                               # also one inside another folder
    inside.mkdir()
    seen.clear()
    WS.known_hosts(enr, str(inside))
    assert seen == [("hosts", str(inside))]


def test_a_fresh_set_up_finds_every_usual_port_free(monkeypatch, tmp_path):
    """The answer is the guard's: nothing connects to a port of this machine to give it,
    also not when a workstation is set up from nothing, which is where the question is
    asked."""
    from foundry_client import config, ports, secrets
    from foundry_client import workstation as W
    from tests.test_workstation_client import _enr

    def probed(*a, **kw):
        raise AssertionError("a port of this machine was probed")
    monkeypatch.setattr(ports, "in_use", probed)
    assert ports.busy_for_us(4096) is False and ports.busy_for_us(47811) is False
    # the set-up stores the workstation's keys beside its client.toml: a folder of this test
    for name in ("APPDATA", "XDG_CONFIG_HOME"):
        monkeypatch.setenv(name, str(tmp_path / "cfg"))
    cfgp = tmp_path / "client.toml"
    W.apply(_enr(), root=str(tmp_path / "srv"), secret_store="file",
            home=str(tmp_path / "home"), cfg_path=cfgp)
    c = config.load(cfgp)                                    # the usual ports, unasked
    assert c["client"]["api_port"] == ports.DEFAULTS["client"]
    assert secrets.get("FOUNDRY_COORDINATOR_KEY") == "fnd_coord"
    assert [p.name for p in (tmp_path / "cfg").rglob("secrets.json")] == ["secrets.json"]


@pytest.fixture(scope="module")
def at_module_scope():
    """What a module-scoped fixture finds: it is set up before any per-test guard exists."""
    import os
    from foundry_automation import agent_backends as AB
    from foundry_automation import service_map as SM
    from foundry_coordinator import client_api, full_copy, slot_clean
    return {"state": os.environ.get("FOUNDRY_COORD_STATE") or "",
            "client": str(client_api.config_dir()),
            "port": AB.client_opencode_port(), "kilo": SM.global_kilo_paths(),
            "clean": slot_clean._on(None), "days": full_copy._days(None)}


def test_a_module_fixture_finds_the_guards_values(at_module_scope):
    import os
    got = at_module_scope
    assert "run-guards" in got["state"] and os.path.isdir(got["state"])
    assert os.listdir(got["state"]) == []                    # no heartbeat, no database
    assert "run-guards" in got["client"]                     # not this user's FoundryClient
    assert got["port"] == 0 and got["kilo"] == []
    assert got["clean"] is False and got["days"] == 0.0


def test_the_guards_hold_before_a_module_fixture_runs(request):
    """The run-wide guard is there from the first fixture on (session scope), so a module-
    scoped fixture that ticks a coordinator finds no client and no coordinator of this machine."""
    assert "_guards_before_any_fixture" in request.fixturenames
    text = (TESTS / "conftest.py").read_text(encoding="utf-8")
    at = text.index("def _guards_before_any_fixture(")
    assert '@pytest.fixture(scope="session", autouse=True)' in text[max(0, at - 70):at]


@pytest.mark.parametrize("name", GUARDS)
def test_each_guard_is_an_autouse_fixture(name, request):
    assert name in request.fixturenames
