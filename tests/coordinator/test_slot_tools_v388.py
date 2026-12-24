"""v0.181.388: a slot installs the tools the game's rokit.toml pins whenever that list moved, by
itself for a source (owner/repo) it has used, and waits for the owner for a new source. Both
slot-checkout scripts, run through bash with stand-ins for rokit, wally, Studio and Rojo."""

from __future__ import annotations

import os
import subprocess

from tests.client.test_studio_slot_w2b_v345 import _checkout, needs_bash, slot  # noqa: F401
from tests.coordinator.test_slot_push_v329 import (SLOT_DIR, _bash, _posix, _stubs, commit,  # noqa: F401
                                                   game, git)
from tests.stand_in import stand_in

TOML = ('# tools managed by Rokit\n\n[tools]\nrojo = "rojo-rbx/rojo@7.7.1"\n'
        'lune = "lune-org/lune@{lune}"\nstylua = "Example-Org/StyLua@2.6.0"   # formatter\n')
INSTALL = "rokit install --no-trust-check"


def _linux(game, tmp_path):
    mirror = tmp_path / "mirror.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(game), str(mirror)], check=True,
                   capture_output=True)
    home = tmp_path / "home"
    home.mkdir()
    bin_, log = _stubs(tmp_path), tmp_path / "calls.log"
    stand_in(bin_ / "rokit", f'#!/bin/sh\necho "rokit $*" >> "{_posix(log)}"\n'
                             f'[ "$1" != install ] || [ ! -f "{_posix(tmp_path / "offline")}" ]\n')
    co = home / "work" / "crash"
    env = {**os.environ, "HOME": _posix(home), "SLOT_PROJECT": "crash", "GAME_SOURCE": _posix(mirror),
           "GAME_CHECKOUT": _posix(co),
           "PATH": _posix(bin_) + os.pathsep + os.environ.get("PATH", "")}

    def run(*args):
        log.write_text("")
        subprocess.run(["git", "-C", str(game), "push", "-q", "-f", str(mirror),
                        "HEAD:refs/heads/main"], check=True, capture_output=True)
        r = subprocess.run([_bash(), _posix(SLOT_DIR / "slot-checkout.sh"), *args], env=env,
                           capture_output=True, timeout=120)
        return r.returncode, r.stdout.decode("utf-8", "replace"), log.read_text(encoding="utf-8")
    return run, home, co


def _at(co):
    return git(co, "rev-parse", "HEAD")


def test_a_newer_version_from_a_source_the_slot_uses_installs_by_itself(game, tmp_path):  # noqa: F811
    one = commit(game, "rokit.toml", TOML.format(lune="0.8.9"))
    run, home, co = _linux(game, tmp_path)
    rc, out, calls = run(one)
    assert rc == 0 and "(first checkout)" in out and INSTALL in calls, out
    assert (home / ".foundry-tool-sources").read_text().split() == [
        "example-org/stylua", "lune-org/lune", "rojo-rbx/rojo"]
    # a commit that leaves the list alone: nothing is installed
    two = commit(game, "src/a.lua", "return 2\n")
    rc, out, calls = run(two)
    assert rc == 0 and "rokit" not in calls, out + calls
    # the game moves to a newer lune: the slot installs it, no one is asked
    three = commit(game, "rokit.toml", TOML.format(lune="0.11.2"))
    rc, out, calls = run(three)
    assert rc == 0 and f"SLOT-CHECKOUT {three} OK" in out and calls.count(INSTALL) == 1, out + calls
    assert "the tools rokit.toml pins are installed" in out and _at(co) == three
    # and back to the older list (another lane's commit): installed again, the same way
    rc, out, calls = run(two)
    assert rc == 0 and calls.count(INSTALL) == 1 and _at(co) == two
    rc, out, calls = run(two)
    assert rc == 0 and "already there" in out and "rokit" not in calls


def test_a_tool_from_a_new_source_waits_for_the_owner(game, tmp_path):  # noqa: F811
    one = commit(game, "rokit.toml", TOML.format(lune="0.8.9"))
    run, home, co = _linux(game, tmp_path)
    assert run(one)[0] == 0
    new = commit(game, "rokit.toml", TOML.format(lune="0.8.9") + 'extra = "Evil-Corp/Tool@1.0.0"\n')
    rc, out, calls = run(new)
    assert rc == 8 and "SLOT-TOOLS new source: evil-corp/tool" in out, out
    assert _at(co) == one and "rokit" not in calls                 # nothing moved, nothing installed
    assert not (home / ".foundry-checkout-pending").exists()       # and no move is left half done
    # naming another source does not let this one in
    rc, out, calls = run(new, "--tool-sources", "some/other")
    assert rc == 8 and _at(co) == one
    # the owner allows it: the move runs and the tool is installed
    rc, out, calls = run(new, "--sync", "rojo", "--tool-sources", "some/other, Evil-Corp/tool")
    assert rc == 0 and f"SLOT-CHECKOUT {new} OK" in out and calls.count(INSTALL) == 1, out
    assert "evil-corp/tool" in (home / ".foundry-tool-sources").read_text().split()
    # from then on the slot has used the source: a newer version needs no word
    newer = commit(game, "rokit.toml", TOML.format(lune="0.8.9") + 'extra = "evil-corp/tool@2.0.0"\n')
    rc, out, calls = run(newer)
    assert rc == 0 and calls.count(INSTALL) == 1, out
    # also after the game dropped the tool for a while
    assert run(commit(game, "rokit.toml", TOML.format(lune="0.8.9")))[0] == 0
    back = commit(game, "rokit.toml", TOML.format(lune="0.8.9") + 'extra = "evil-corp/tool@2.1.0"\n')
    rc, out, calls = run(back)
    assert rc == 0 and calls.count(INSTALL) == 1, out


def test_an_entry_that_cannot_be_read_is_refused_not_installed(game, tmp_path):  # noqa: F811
    one = commit(game, "rokit.toml", TOML.format(lune="0.8.9"))
    run, home, co = _linux(game, tmp_path)
    assert run(one)[0] == 0
    good = TOML.format(lune="0.8.9")
    for text in (good + 'odd = { github = "evil-corp/tool", version = "1" }\n',
                 good + 'odd = "evil-corp/tool"\n',
                 good + 'odd = "https://example.com/tool@1.0"\n',
                 good + '"quoted name" = "evil-corp/tool@1.0"\n',
                 # the same tools table written in ways a TOML reader takes and a line reader
                 # could miss: each is a line that is not one of the three kinds
                 '[ tools ]\nx = "evil-corp/tool@1.0"\n',
                 '["tools"]\nx = "evil-corp/tool@1.0"\n',
                 'tools = { x = "evil-corp/tool@1.0" }\n',
                 'tools.x = "evil-corp/tool@1.0"\n',
                 '\ufeff[tools]\nx = "evil-corp/tool@1.0"\n',
                 # bytes a text tool may stop at: the lines after them are still read
                 '# a\x00b\n[tools]\nx = "evil-corp/tool@1.0"\n',
                 good + 'x\x00y = "evil-corp/tool@1.0"\n',
                 good + '\n[other]\ny = 1\n'):
        bad = commit(game, "rokit.toml", text)
        rc, out, calls = run(bad, "--tool-sources", "evil-corp/tool")
        assert rc == 8 and "SLOT-TOOLS a line in rokit.toml could not be read" in out, text
        assert _at(co) == one and "rokit" not in calls
    fine = commit(game, "rokit.toml", "  [tools]   # the tools\r\n" + 'lune = \'lune-org/lune@0.9.0\'\r\n')
    assert run(fine)[0] == 0


def test_another_tool_list_that_rokit_reads_is_refused(game, tmp_path):  # noqa: F811
    one = commit(game, "rokit.toml", TOML.format(lune="0.8.9"))
    run, home, co = _linux(game, tmp_path)
    assert run(one)[0] == 0
    for name in ("aftman.toml", "foreman.toml"):
        bad = commit(game, name, '[tools]\nx = "evil-corp/tool@1.0"\n')
        rc, out, calls = run(bad)
        assert rc == 8 and f"SLOT-TOOLS the commit has {name}" in out, out
        assert _at(co) == one and "rokit" not in calls
        git(game, "rm", "-q", name)
        git(game, "commit", "-q", "-m", "drop it")
    assert run(git(game, "rev-parse", "HEAD"))[0] == 0


def test_a_tool_list_under_a_name_in_another_case_is_refused(game, tmp_path):  # noqa: F811
    """A disk that does not tell the cases apart (a Windows slot) hands Rokit.toml to rokit as
    the real file."""
    one = commit(game, "rokit.toml", TOML.format(lune="0.8.9"))
    run, home, co = _linux(game, tmp_path)
    assert run(one)[0] == 0
    git(game, "mv", "rokit.toml", "Rokit.toml")
    bad = commit(game, "Rokit.toml", '[tools]\nx = "evil-corp/tool@1.0"\n')
    rc, out, calls = run(bad, "--tool-sources", "evil-corp/tool")
    assert rc == 8 and "SLOT-TOOLS the commit has Rokit.toml" in out, out
    assert _at(co) == one and "rokit" not in calls
    git(game, "mv", "Rokit.toml", "rokit.toml")
    commit(game, "rokit.toml", TOML.format(lune="0.8.9"))
    worse = commit(game, "AFTMAN.TOML", '[tools]\nx = "evil-corp/tool@1.0"\n')
    rc, out, calls = run(worse)
    assert rc == 8 and "AFTMAN.TOML" in out and _at(co) == one


def test_a_list_that_did_not_move_is_not_asked_about(game, tmp_path):  # noqa: F811
    """A game whose file has always held a line this check cannot read, or another tool list:
    its gates run as before; only a commit that changes a tool list is looked at."""
    commit(game, "aftman.toml", '[tools]\nold = "old-corp/tool@1.0"\n')
    one = commit(game, "rokit.toml", TOML.format(lune="0.8.9") + 'odd = { path = "x" }\n')
    run, home, co = _linux(game, tmp_path)
    rc, out, calls = run(one)
    assert rc == 0 and "(first checkout)" in out, out
    two = commit(game, "src/a.lua", "return 7\n")
    rc, out, calls = run(two)
    assert rc == 0 and f"SLOT-CHECKOUT {two} OK" in out and "rokit" not in calls, out


def test_a_failed_install_ends_the_move_and_the_next_one_installs(game, tmp_path):  # noqa: F811
    one = commit(game, "rokit.toml", TOML.format(lune="0.8.9"))
    run, home, co = _linux(game, tmp_path)
    assert run(one)[0] == 0
    two = commit(game, "rokit.toml", TOML.format(lune="0.11.2"))
    (tmp_path / "offline").write_text("")
    rc, out, calls = run(two)
    assert rc != 0 and "OK" not in out and "rokit could not install the tools" in out
    assert (home / ".foundry-checkout-pending").exists()
    (tmp_path / "offline").unlink()
    rc, out, calls = run(two)
    assert rc == 0 and calls.count(INSTALL) == 1 and "already there" not in out, out


def test_a_slot_from_before_this_release_looks_once(game, tmp_path):  # noqa: F811
    """No record of what it installed: the first move looks at the tools once. The sources of the
    commit it stands on count as used, and a look that fails when the list did not move is a
    note, not a failed gate."""
    one = commit(game, "rokit.toml", TOML.format(lune="0.8.9"))
    run, home, co = _linux(game, tmp_path)
    assert run(one)[0] == 0
    (home / ".foundry-tools-done").unlink()
    (home / ".foundry-tool-sources").unlink()
    # the same commit again: one look, then none
    rc, out, calls = run(one)
    assert rc == 0 and "already there" in out and calls.count(INSTALL) == 1, out
    rc, out, calls = run(one)
    assert rc == 0 and "rokit" not in calls
    # no record and rokit cannot be reached: a note, and the move ends well
    (home / ".foundry-tools-done").unlink()
    (home / ".foundry-tool-sources").unlink()
    (tmp_path / "offline").write_text("")
    two = commit(game, "src/a.lua", "return 3\n")
    rc, out, calls = run(two)
    assert rc == 0 and f"SLOT-CHECKOUT {two} OK" in out and "note: rokit could not look" in out, out
    (tmp_path / "offline").unlink()
    # without a record the commit it stands on says which sources it uses
    three = commit(game, "rokit.toml", TOML.format(lune="0.11.2"))
    rc, out, calls = run(three)
    assert rc == 0 and calls.count(INSTALL) == 1, out


def test_a_game_without_a_tool_list_is_as_before(game, tmp_path):  # noqa: F811
    one = commit(game, "src/a.lua", "return 1\n")
    run, home, co = _linux(game, tmp_path)
    rc, out, calls = run(one, "--tool-sources", "a/b")
    assert rc == 0 and "rokit" not in calls
    rc, out, calls = run(commit(game, "src/a.lua", "return 2\n"))
    assert rc == 0 and "rokit" not in calls


@needs_bash
def test_a_windows_slot_does_the_same(slot, tmp_path):  # noqa: F811
    lg = tmp_path / "rokit.log"
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    home = tmp_path / "rokit-home"
    (home / "bin").mkdir(parents=True)
    stand_in(fakebin / "rokit", f'''#!/usr/bin/env bash
echo "$*" >> "{_posix(lg)}"
case "$1" in install) : > "$ROKIT_ROOT/bin/rojo.exe" ;; esac
''')
    slot["env"]["PATH"] = str(fakebin) + os.pathsep + os.environ.get("PATH", "")
    slot["env"]["FOUNDRY_ROKIT_ROOT"] = _posix(home)
    log = slot["log"]
    one = slot["commit"]("rokit.toml", TOML.format(lune="0.8.9"))
    r = _checkout(slot, "slot/T1")
    assert r.returncode == 0 and "(first checkout)" in r.stdout, r.stdout + r.stderr
    assert "install --no-trust-check" in log("rokit.log")
    slot["commit"]("b.lua", "return 2\n")
    assert _checkout(slot, "slot/T1").returncode == 0 and not log("rokit.log")
    two = slot["commit"]("rokit.toml", TOML.format(lune="0.11.2"))
    r = _checkout(slot, "slot/T1")
    assert r.returncode == 0 and r.stdout.strip().splitlines()[-1] == f"SLOT-CHECKOUT {two} OK", r.stdout
    assert log("rokit.log") == ["install --no-trust-check"]
    slot["commit"]("rokit.toml", TOML.format(lune="0.11.2") + 'extra = "Evil-Corp/Tool@1.0.0"\n')
    r = _checkout(slot, "slot/T1")
    assert r.returncode == 8 and "SLOT-TOOLS new source: evil-corp/tool" in r.stdout, r.stdout
    co = slot["root"] / "work" / "MyGame"
    assert git(co, "rev-parse", "HEAD") == two and not log("rokit.log")
    assert not (slot["root"] / ".foundry-checkout-pending").exists()
    r = _checkout(slot, "slot/T1", "--tool-sources", "evil-corp/tool")
    assert r.returncode == 0 and log("rokit.log") == ["install --no-trust-check"], r.stdout + r.stderr
    assert one != two


def test_both_scripts_carry_the_same_rule():
    """The block is the same text in both, but for where each keeps its two record files."""
    def block(path, state):
        text = path.read_text(encoding="utf-8")
        a = text.index("# v0.181.388: the tools the game pins.")
        b = text.index('echo "$target" > "$PENDING"', a)
        return text[a:b].replace(state, "<STATE>")
    assert block(SLOT_DIR / "slot-checkout.sh", "$HOME") == \
        block(SLOT_DIR / "windows" / "slot-checkout", "$STATE")
