"""v0.181.372: a slot whose move to a commit did not end (packages not installed, Studio not
opened) does all of its steps again at the next gate, instead of answering "already there"."""

import os
import subprocess

from tests.client.test_studio_slot_w2b_v345 import _checkout, needs_bash, slot  # noqa: F401
from tests.coordinator.test_slot_push_v329 import (SLOT_DIR, _bash, _posix, _stubs, commit,  # noqa: F401
                                                   game, git)
from tests.stand_in import stand_in


def _linux(game, tmp_path):
    mirror = tmp_path / "mirror.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(game), str(mirror)], check=True, capture_output=True)
    home = tmp_path / "home"
    home.mkdir()
    bin_, log = _stubs(tmp_path), tmp_path / "calls.log"
    stand_in(bin_ / "wally", f'#!/bin/sh\necho "wally $*" >> "{_posix(log)}"\n'
                             f'[ ! -f "{_posix(tmp_path / "offline")}" ]\n')
    env = {**os.environ, "HOME": _posix(home), "SLOT_PROJECT": "crash", "GAME_SOURCE": _posix(mirror),
           "GAME_CHECKOUT": _posix(home / "work" / "crash"),
           "PATH": _posix(bin_) + os.pathsep + os.environ.get("PATH", "")}

    def run(*args):
        log.write_text("")
        r = subprocess.run([_bash(), _posix(SLOT_DIR / "slot-checkout.sh"), *args], env=env,
                           capture_output=True, timeout=120)
        return r.returncode, r.stdout.decode("utf-8", "replace"), log.read_text(encoding="utf-8")

    def push():
        subprocess.run(["git", "-C", str(game), "push", "-q", str(mirror), "HEAD:refs/heads/main"],
                       check=True, capture_output=True)
    return run, push, home / ".foundry-checkout-pending"


def test_a_linux_slot_whose_packages_failed_installs_them_the_next_time(game, tmp_path):  # noqa: F811
    commit(game, "wally.toml", "[package]\n")
    run, push, mark = _linux(game, tmp_path)
    offline = tmp_path / "offline"
    # the first checkout, offline: the commit is checked out, its packages are not there
    offline.write_text("")
    head = git(game, "rev-parse", "HEAD")
    rc, out, calls = run(head)
    assert rc != 0 and "OK" not in out and mark.exists()
    rc, out, calls = run(head)
    assert rc != 0 and "wally install" in calls                    # still offline: still not OK
    offline.unlink()
    rc, out, calls = run(head)
    assert rc == 0 and f"SLOT-CHECKOUT {head} OK" in out and "already there" not in out, out
    assert "wally install" in calls and "studio-reopen --wait" in calls and not mark.exists()
    rc, out, calls = run(head)
    assert rc == 0 and "already there" in out and "wally" not in calls
    # a later move, for a project that pushes its scripts itself
    run(head, "--sync", "mcp_push")
    new = commit(game, "wally.toml", "[package]\nname = 'x'\n")
    push()
    offline.write_text("")
    assert run(new, "--sync", "mcp_push")[0] != 0
    offline.unlink()
    rc, out, calls = run(new, "--sync", "mcp_push")
    assert rc == 0 and "wally install" in calls and "studio-reopen --wait" in calls


@needs_bash
def test_a_windows_slot_whose_studio_did_not_open_opens_it_the_next_time(slot):  # noqa: F811
    assert _checkout(slot, "slot/T1").returncode == 0
    good, log = slot["env"]["FOUNDRY_STUDIO_REOPEN"], slot["log"]
    log("client.log"), log("reopen.log")
    bad = slot["root"].parent / "bad-reopen"
    stand_in(bad, "#!/usr/bin/env bash\nexit 1\n")
    sha = slot["commit"]("b.lua", "return 2\n")
    slot["env"]["FOUNDRY_STUDIO_REOPEN"] = _posix(bad)
    r = _checkout(slot, "slot/T1")
    assert r.returncode != 0 and (slot["root"] / ".foundry-checkout-pending").exists()
    slot["env"]["FOUNDRY_STUDIO_REOPEN"] = good
    log("client.log")
    r = _checkout(slot, "slot/T1")
    assert r.returncode == 0 and r.stdout.strip().splitlines()[-1] == f"SLOT-CHECKOUT {sha} OK", r.stdout
    assert log("client.log") == ["restart rojo"] and log("reopen.log") == ["reopen T1 --wait"]
    assert not (slot["root"] / ".foundry-checkout-pending").exists()
    assert "already there" in _checkout(slot, "slot/T1").stdout
