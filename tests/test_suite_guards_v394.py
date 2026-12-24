"""v0.181.394: no test starts ssh towards another machine.

What the test process starts through `subprocess` (asyncio's children too) goes past a guard
(tests/conftest.py, _guard_ssh_starts, set for the whole run):

- `ssh`, `scp` and `sftp` towards a host other than this machine are not started. The call
  raises AssertionError, and the test fails at its end even when the product swallowed that.
- `git` gets as its ssh a program that refuses, unless the test has set a stand-in for it: in
  GIT_SSH_COMMAND, in the repository's core.sshCommand, as `-c core.sshCommand=`, or in GIT_SSH.

A shell command line, a script or another program that a test starts is not looked into: what
it starts itself is its test's to stand in for. (git started that way has the refusing ssh when
it was handed the environment of the run.)

How a test gives the product a stand-in:

- for one of the product's own functions that reaches the host: `monkeypatch.setattr` on it
  (`slots._git`, `slots._quiet`, `slotkeep._run`);
- for the program: a script the test writes into `tmp_path` (tests/stand_in.py), named by its
  path in the slot's own `"ssh": [...]` list, alone or after the interpreter that runs it. For
  ssh, scp and sftp themselves one on PATH also counts, except on Windows, which looks a bare
  name up in its own way.

No test here can reach another machine when the guard has a hole: what is started in the place
of ssh, scp, sftp or git is a script of the test's own, until the guard's answer for the very
command has been looked at."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests import conftest as CF
from tests.stand_in import stand_in

FAR = "studio@192.0.2.5"                      # an address kept for examples: nobody is there
WORD = b"no ssh towards another machine in tests"
# a command no test made, and harmless: were it ever started, it would only end with 9
NOBODYS = [sys.executable, "-c", "import sys; sys.exit(9)"]
needs_git = pytest.mark.skipif(not shutil.which("git"), reason="git not installed")


def _guard_is_on() -> None:
    assert "_guard_ssh_starts" in subprocess.Popen.__init__.__qualname__, "the run-wide ssh guard is not set"
    assert CF._SSH["gate"] and os.environ.get("GIT_SSH_COMMAND") == CF._SSH["gate"]
    assert Path(shlex.split(CF._SSH["gate"])[1]).is_file()
    assert not CF._is_a_stand_in([sys.executable])              # the temp folders hold no real program


def _program(tmp_path, name: str, code: int = 7) -> Path:
    """A harmless program of that name: it writes down its words and the ssh git would use."""
    body, seen = tmp_path / f"{name}_body.py", tmp_path / f"{name}.seen"
    body.write_text("import os, sys\nwith open(sys.argv[1], 'a', encoding='utf-8') as f:\n"
                    "    f.write(' '.join(sys.argv[2:]) + '|' + os.environ.get('GIT_SSH_COMMAND', '') + '\\n')\n"
                    f"sys.exit({code})\n", encoding="utf-8")
    if os.name == "nt":
        prog = tmp_path / f"{name}.bat"
        prog.write_text(f'@"{sys.executable}" "{body}" "{seen}" %*\r\n@exit /b {code}\r\n', encoding="utf-8")
        return prog
    prog = tmp_path / name
    stand_in(prog, f'#!/bin/sh\nexec "{sys.executable}" "{body}" "{seen}" "$@"\n')
    return prog


def _seen(tmp_path, name: str) -> list:
    p = tmp_path / f"{name}.seen"
    return p.read_text(encoding="utf-8").splitlines() if p.exists() else []


# ---- it holds for the run

def test_the_guard_is_an_autouse_fixture_and_holds_for_the_run(request):
    assert "_no_ssh_towards_a_real_host" in request.fixturenames
    _guard_is_on()


@pytest.fixture(scope="module")
def at_module_scope():
    """What a module-scoped fixture finds: it is set up before any per-test guard exists."""
    return {"popen": subprocess.Popen.__init__.__qualname__, "git": os.environ.get("GIT_SSH_COMMAND") or "",
            "canary": os.environ.get("FOUNDRY_CLIENT_SECRET_GUARD_CANARY")}


def test_a_module_fixture_finds_the_guard_too(at_module_scope):
    assert "_guard_ssh_starts" in at_module_scope["popen"]
    assert at_module_scope["git"] == CF._SSH["gate"]


def test_a_variable_of_the_starting_shell_is_gone_for_the_run(at_module_scope):
    """tests/conftest.py sets one such variable before the run's guards, as a shell that starts
    the suite might; the run-wide removal has taken it away."""
    text = Path(CF.__file__).read_text(encoding="utf-8")
    assert 'os.environ["FOUNDRY_CLIENT_SECRET_GUARD_CANARY"] = ' in text      # it was set
    assert at_module_scope["canary"] is None                                    # and is gone
    assert "FOUNDRY_CLIENT_SECRET_GUARD_CANARY" not in os.environ


# ---- ssh, scp, sftp

@pytest.mark.parametrize("name, words", [
    ("ssh", ["-o", "BatchMode=yes", "-i", "some/key", FAR, "true"]),
    ("scp", ["-o", "BatchMode=yes", "a.txt", FAR + ":/tmp/a.txt"]),
    ("sftp", ["-b", "batch.txt", FAR]),
])
def test_ssh_scp_and_sftp_towards_another_machine_are_not_started(tmp_path, monkeypatch, name, words):
    """A harmless program of that name, which the guard is told is nobody's stand-in: it is
    refused before it starts, and the refusal is noted for the end of the test."""
    _guard_is_on()
    prog = _program(tmp_path, name)
    with monkeypatch.context() as m:
        m.setattr(CF, "_is_a_stand_in", lambda *a, **kw: False)
        with pytest.raises(AssertionError, match="no test may reach another machine"):
            subprocess.run([str(prog), *words], capture_output=True, timeout=60)
    assert _seen(tmp_path, name) == []                          # it did not run
    [note] = CF._REFUSED
    del CF._REFUSED[:]                                          # taken back: this test expects it
    assert f"started {name} towards 192.0.2.5" in note
    assert "test_ssh_scp_and_sftp_towards" in note              # and it says where it was
    assert "started at tests/test_suite_guards_v394.py:" in note


def test_the_products_own_command_line_for_a_slot_is_refused():
    from foundry_coordinator import slots
    slot = {"id": "slot-9", "host": FAR, "container": "studio-slot-9"}
    argv = slots.host_argv(slot, ["git", "-C", "/srv/x.git", "config", "receive.shallowUpdate", "true"])
    assert CF._program_name(argv[0]) == "ssh" and FAR in argv
    assert "192.0.2.5" in CF._ssh_refusal(argv)                 # looked at, not started


def test_a_refusal_the_product_swallowed_fails_the_test_at_its_end():
    text = Path(CF.__file__).read_text(encoding="utf-8")
    at = text.index("def _no_ssh_towards_a_real_host(")
    assert "_refusals_fail()\n    yield\n    _refusals_fail()" in text[at:at + 500]
    CF._REFUSED.append("a test started ssh towards 192.0.2.5: swallowed")
    with pytest.raises(pytest.fail.Exception, match="swallowed"):
        CF._refusals_fail()
    assert CF._REFUSED == []                                   # and nothing is left for the next


@pytest.mark.parametrize("argv, refused", [
    (["ssh", "-p", "22", "127.0.0.1", "true"], False),         # this machine: a test's own server
    (["ssh", "user@localhost"], False),
    (["ssh", "localhost", "ssh", FAR], False),                 # (what runs there is not read)
    (["scp", "a.txt", "[::1]:/tmp/a"], False),
    (["scp", "a.txt", "dir/b.txt"], False),                    # two local files
    (["ssh", "-i", "k", "-o", "BatchMode=yes", FAR], True),
    (["ssh", "-N", "-L", "1:127.0.0.1:2", FAR], True),
    (["ssh", "-p2222", "--", FAR, "true"], True),
    (["ssh", "ssh://u@192.0.2.5:2222/"], True),
    (["ssh", "u@[2001:db8::1]", "true"], True),
    (["ssh", "a-name-of-the-users-ssh-config"], True),
    (["ssh", "-J", "far.example", "localhost"], True),         # by way of another machine
    (["ssh", "-vJ", "far.example", "localhost"], True),
    (["ssh", "-o", "HostName=192.0.2.5", "localhost"], True),
    (["ssh", "-oProxyCommand=nc far.example 22", "localhost"], True),
    (["ssh", "-o", "ProxyCommand=none", "localhost"], False),
    (["ssh", "-o", "ProxyCommand ssh -W h:22 far.example", "localhost"], True),   # a space for the =
    (["ssh", "-o", "HostName 192.0.2.5", "localhost"], True),
    (["ssh", "-o", 'HostName="127.0.0.1"', "localhost"], False),
    (["ssh", "localhost", "-J", "far.example", "true"], True),  # options go on after the host
    (["scp", "-P", "2222", "a", "u@192.0.2.9:b"], True),
    (["scp", "-O", FAR + ":/x", "here"], True),                # -O, -p, -r take no value
    (["scp", "-r", "-p", FAR + ":/x", "."], True),
    (["sftp", "-p", FAR], True),
    (["C:/Windows/System32/OpenSSH/ssh.exe", FAR], True),
    (["/no/such/folder/ssh", FAR], True),                      # installed here or not
    ("ssh -o BatchMode=yes " + FAR + " true", True),
    ([b"ssh", FAR.encode()], True),
    (["python", "-c", "print('ssh studio@192.0.2.5')"], False),
    ([], False), ("", False),
])
def test_which_command_lines_are_refused(monkeypatch, argv, refused):
    """The reading alone: the same on a machine with no ssh, or with a stand-in on its PATH."""
    monkeypatch.setattr(CF, "_is_a_stand_in", lambda *a, **kw: False)
    assert bool(CF._ssh_refusal(argv)) is refused


def test_a_drive_letter_is_no_host_on_windows_only(monkeypatch):
    monkeypatch.setattr(CF, "_is_a_stand_in", lambda *a, **kw: False)
    assert bool(CF._ssh_refusal(["scp", "C:\\a.txt", "D:/b.txt"])) is (os.name != "nt")


def test_what_counts_as_a_tests_own_program(tmp_path):
    prog = _program(tmp_path, "ssh")
    script = tmp_path / "ssh.py"
    script.write_text("", encoding="utf-8")
    assert CF._is_a_stand_in([str(prog), FAR])                              # by its path
    assert CF._is_a_stand_in([sys.executable, str(script), FAR])            # after its interpreter
    assert CF._is_a_stand_in(["bash", "-e", str(script), FAR])
    # a bare name: the child's PATH decides, but not on Windows
    assert CF._is_a_stand_in(["ssh", FAR], {"PATH": str(tmp_path)}) is (os.name != "nt")
    nowhere = {"PATH": str(tmp_path / "empty")}
    for words in ([], ["ssh", FAR], [str(tmp_path / "gone" / "ssh"), FAR], [sys.executable],
                  [sys.executable, "-c", "pass"], [sys.executable, shutil.__file__]):
        assert not CF._is_a_stand_in(words, nowhere), words


def test_a_stand_in_a_test_made_is_started(tmp_path):
    _guard_is_on()
    prog = _program(tmp_path, "ssh")
    r = subprocess.run([str(prog), "-o", "BatchMode=yes", FAR, "true"], capture_output=True, timeout=60)
    assert r.returncode == 7
    assert _seen(tmp_path, "ssh")[0].split("|")[0] == f"-o BatchMode=yes {FAR} true"
    assert CF._REFUSED == []


def test_the_program_git_gets_keeps_only_a_tests_own_ssh(tmp_path):
    """Its own judgement, asked without starting anything."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("ssh_gate", shlex.split(CF._SSH["gate"])[1])
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    script = tmp_path / "far.py"
    script.write_text("", encoding="utf-8")
    assert gate.stand_in([sys.executable, str(script)]) and gate.stand_in([str(script)])
    for words in ([], ["ssh"], ["ssh", "-i", "key"], [str(tmp_path / "gone")], NOBODYS,
                  shlex.split(CF._SSH["gate"])):                   # (itself: it would never end)
        assert not gate.stand_in(words), words


# ---- git

def _envs(tmp_path) -> list:
    """What the product may hand git: nothing, an ssh of its own, an env without ours, GIT_SSH."""
    bare = {k: v for k, v in os.environ.items() if k not in ("GIT_SSH_COMMAND", "GIT_SSH")}
    return [None, {**os.environ, "GIT_SSH_COMMAND": "ssh -i /nonexistent/key -o BatchMode=yes"}, bare,
            {**bare, "GIT_SSH_COMMAND": ""}, {**bare, "GIT_SSH": NOBODYS[0]}]


def test_every_git_start_gets_the_refusing_ssh(tmp_path):
    """First what the guard answers, then what a program named git is really given."""
    _guard_is_on()
    prog = _program(tmp_path, "git", 0)
    for env in _envs(tmp_path):
        assert (CF._git_env(["git", "push"], env) or os.environ)["GIT_SSH_COMMAND"] == CF._SSH["gate"]
        subprocess.run([str(prog), "push"], env=env, capture_output=True, timeout=60, check=True)
    subprocess.run([str(prog), "-c", "core.sshCommand=ssh -i k", "push"], capture_output=True, timeout=60)
    assert [x.split("|")[1] for x in _seen(tmp_path, "git")] == [CF._SSH["gate"]] * 6
    # a command that is not git keeps its environment
    env = {"GIT_SSH_COMMAND": "ssh"}
    assert CF._git_env(["python", "x.py"], env) is env


def _git(tmp_path, *args, env=None):
    return subprocess.run(["git", "-C", str(tmp_path), *args], capture_output=True, timeout=120, env=env)


@needs_git
def test_git_opens_no_ssh_connection(tmp_path):
    """The real git with an ssh address ends at once with the refusing program's own word."""
    _guard_is_on()
    assert _git(tmp_path, "init", "-q").returncode == 0
    for env in _envs(tmp_path):                            # looked at before git is started
        assert (CF._git_env(["git", "ls-remote"], env) or os.environ)["GIT_SSH_COMMAND"] == CF._SSH["gate"]
        r = _git(tmp_path, "ls-remote", "--", f"ssh://{FAR}/srv/studio-slot/game.git", env=env)
        assert r.returncode != 0 and WORD in r.stderr, r.stderr
    # a command of the repository's own that no test made is refused by the program itself
    theirs = " ".join(f'"{w}"' for w in NOBODYS).replace("\\", "/")
    assert _git(tmp_path, "config", "core.sshCommand", theirs).returncode == 0
    r = _git(tmp_path, "ls-remote", "--", f"{FAR}:game.git")
    assert r.returncode != 0 and WORD in r.stderr, r.stderr
    assert CF._REFUSED == []                 # (git is not refused; its ssh is a program that says no)


@needs_git
def test_git_uses_a_stand_in_however_the_test_sets_it(tmp_path):
    _guard_is_on()
    script = tmp_path / "far.py"
    seen = tmp_path / "far.seen"
    script.write_text("import sys\nwith open(%r, 'a', encoding='utf-8') as f:\n"
                      "    f.write(' '.join(sys.argv[1:]) + '\\n')\nsys.exit(7)\n" % str(seen), encoding="utf-8")
    cmd = '"{}" "{}"'.format(sys.executable.replace("\\", "/"), str(script).replace("\\", "/"))
    assert _git(tmp_path, "init", "-q").returncode == 0
    url = f"ssh://{FAR}/srv/x.git"
    bare = {k: v for k, v in os.environ.items() if k not in ("GIT_SSH_COMMAND", "GIT_SSH")}

    def asked(*args, env=None) -> bool:
        seen.unlink(missing_ok=True)
        r = _git(tmp_path, *args, "ls-remote", "--", url, env=env)
        return r.returncode != 0 and WORD not in r.stderr and FAR in (
            seen.read_text(encoding="utf-8") if seen.exists() else "")
    assert asked(env={**os.environ, "GIT_SSH_COMMAND": cmd})        # the environment
    assert asked("-c", f"core.sshCommand={cmd}")                      # one command's own setting
    assert not asked()                                                # none set: refused
    assert _git(tmp_path, "config", "core.sshCommand", cmd).returncode == 0
    assert asked() and asked(env=bare)                                # the repository's setting


@needs_git
def test_a_git_command_that_needs_no_ssh_is_as_it_was(tmp_path):
    _guard_is_on()
    assert _git(tmp_path, "init", "-q").returncode == 0
    (tmp_path / "a.txt").write_text("x\n", encoding="utf-8")
    assert _git(tmp_path, "add", "a.txt").returncode == 0
    r = _git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "one")
    assert r.returncode == 0, r.stderr
    assert _git(tmp_path, "log", "--oneline").stdout.count(b"\n") == 1


# ---- the gate runner's own doctor, with the guard of v0.181.392 (its Rojo question)

from tests.coordinator.test_slot_account_v371 import Signed, game, toml   # noqa: E402,F401  (game: a fixture)


def test_the_gate_runners_real_doctor_opens_no_connection_to_rojo(game, monkeypatch):  # noqa: F811
    """The product's own doctor, with stand-ins for the two Studio servers and connecting
    forbidden: its Rojo line carries the guard's answer."""
    import socket
    from types import SimpleNamespace
    from foundry_coordinator.projects.roblox import studio_gate as SG
    assert "_guard_endpoints" in SG.run_doctor.__qualname__               # the guard, before a call
    toml(game)
    assert SG.rojo_port(str(game)) in CF._USUAL_PORTS
    lines = []
    st = Signed("5")
    st.client = SimpleNamespace(tool_names=lambda: ["execute_luau"])       # the official MCP
    st.studio_id, st.studio_name = "1", "Studio"

    def no_state(*a, **k):                        # the doctor's other reads are not this test's
        raise SG.M.McpError("not in this test")
    st.call = no_state
    own = st.execute_luau

    def run(code, datamodel="Edit", timeout=120.0):
        if "StudioDeviceSimulatorService" in code:
            return {"text": "{}", "is_error": False}
        return own(code, datamodel, timeout)
    st.execute_luau = run

    def asked(*a, **kw):
        raise AssertionError("a connection was opened")
    with monkeypatch.context() as m:
        m.setattr(socket, "create_connection", asked)
        SG.run_doctor(str(game), None, out=lines.append, official=st,
                      community=SimpleNamespace(tool_names=lambda: ["capture_screenshot"]))
    rojo = [x for x in "\n".join(map(str, lines)).splitlines() if "doctor.rojo" in x]
    assert rojo and "FAIL" in rojo[0] and "no live services in tests" in rojo[0], lines
