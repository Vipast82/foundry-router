"""v0.181.365 (phase 8 R2b): the way back to a release before the first signed one, and the way to it.

docs/RELEASE_SIGNING.md, "Going back", tells the owner what each machine does. These run the steps it
names: the client's own rollback and the one by hand, a Linux slot's image, a Windows slot's
installer; with v0.181.363's own files (from its tag) where an older release is the one that runs."""
import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

import tests.test_installer_d62b_v354 as D62B
import tests.test_installer_v355 as V355
from foundry_client import release_source as CS
from foundry_client import selfupdate as U
from foundry_platform import sshsig
from tests.client import test_selfupdate_v257 as SU
from tests.client.test_selfupdate_v257 import env, g, release, repos, run, updater  # noqa: F401  (fixtures)
from tests.release_key import KEY, SINCE
from tests.test_installer_sums_v356 import Slot, _fetches, _ran, _stopped, _text
from tests.test_installer_sums_v356 import SHELLS, needs_ps
from tests.test_release_fetch_sh_v363 import REL, built, fs, git, host, slot_env  # noqa: F401  (a fixture)
from tests.test_release_fetch_sh_v363 import pytestmark as needs_git_bash
from tests.test_release_fetch_v363 import OLD

ROOT = Path(__file__).resolve().parents[1]
BEFORE = "0.181.363"


def _at(tag: str, path: str) -> str:
    r = subprocess.run(["git", "-C", str(ROOT), "show", f"{tag}:{path}"], capture_output=True)
    if r.returncode:
        pytest.skip(f"no {tag} in this clone")
    return r.stdout.decode("utf-8").replace("\r\n", "\n")


# ----------------------------------------------------------------------------- the client

@pytest.fixture()
def no_network(monkeypatch):
    """Any read of a release file fails the test; the shipped key is pinned."""
    assert sshsig.RELEASE_SIGNERS == (KEY,) and sshsig.SIGS_FROM == SINCE
    seen = []
    monkeypatch.setattr(CS, "read", lambda src, url, *a, **kw: seen.append(url) or (404, b""))
    return seen


def _at_363(origin, deploy) -> None:
    release(origin, BEFORE)
    g(deploy, "fetch", "-q", "--tags", "origin")
    g(deploy, "-c", "advice.detachedHead=false", "checkout", "-q", "--detach", f"v{BEFORE}")
    release(origin, SINCE)


def test_a_failed_update_goes_back_to_363_by_itself(env, no_network, monkeypatch):  # noqa: F811
    cfg, origin, deploy = env
    _at_363(origin, deploy)
    ops = SU.FakeOps(cfg, deploy, new_release=BEFORE)             # .364 never beats
    up, _m = updater(cfg, ops, current=BEFORE)
    # the release is let in (its signature cannot be made here); all after it is the real code
    monkeypatch.setattr(U.RG, "signed", lambda *a: None)
    job = run(up, f"v{SINCE}")
    assert job["status"] == "rolled_back", job
    assert g(deploy, "describe", "--tags", "--exact-match") == f"v{BEFORE}" and no_network == []
    assert not any(SU.paused(cfg).values())


def test_back_by_hand_as_the_guide_says_and_forward_again(env, no_network, monkeypatch):  # noqa: F811
    cfg, origin, deploy = env
    _at_363(origin, deploy)
    with monkeypatch.context() as m:                              # .363's client: no key pinned
        m.setattr(sshsig, "RELEASE_SIGNERS", ())
        m.setattr(sshsig, "SIGS_FROM", "")
        up, _m = updater(cfg, SU.FakeOps(cfg, deploy), current=BEFORE)
        job = run(up, f"v{SINCE}")
        assert job["phase"] == "verifying_client", job
    # the fresh client is .364's: it finishes the job .363's started
    up, _m = updater(cfg, SU.FakeOps(cfg, deploy), current=SINCE)
    assert up.run_job()["status"] == "done"
    assert g(deploy, "describe", "--tags", "--exact-match") == f"v{SINCE}"
    # Update now does not go back, and names the guide
    back = run(up, f"v{BEFORE}")
    assert back["status"] == "failed" and f"older than v{SINCE}" in back["error"]
    assert 'docs/RELEASE_SIGNING.md, "Going back"' in back["error"]
    assert g(deploy, "describe", "--tags", "--exact-match") == f"v{SINCE}"
    # CLIENT_MANAGER.md, "Rolling back an update": both forms of step 3
    for ref in (f"refs/foundry/pre-update/{job['id']}", f"v{BEFORE}"):
        g(deploy, "checkout", "-q", "--detach", ref)
        assert g(deploy, "describe", "--tags", "--exact-match") == f"v{BEFORE}"
    assert no_network == []
    doc = (ROOT / "docs/CLIENT_MANAGER.md").read_text(encoding="utf-8")
    assert "git checkout --detach refs/foundry/pre-update/<id>" in doc


# v0.181.363's own client, in a process of its own: its tests' stand-ins, its selfupdate.py
OLD_CLIENT = r'''
import copy, json, os, subprocess, sys
from pathlib import Path
from foundry_client import config, release_source as CS, secrets, selfupdate as U
from foundry_coordinator.store import Store
from foundry_platform import sshsig
from tests.client import test_selfupdate_v257 as SU
tree, tmp, since = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
assert Path(U.__file__).resolve().is_relative_to(tree.resolve()) and not sshsig.RELEASE_SIGNERS
read = []
CS.read = lambda src, url, *a, **kw: read.append(url) or (404, b"")
secrets._kr = lambda: None
origin, deploy, state = tmp / "origin", tmp / "deploy", tmp / "state"
origin.mkdir(); state.mkdir()
SU.g(origin, "init", "-q", "-b", "main")
SU.release(origin, "0.181.363")
subprocess.run(["git", "clone", "-q", str(origin), str(deploy)], check=True)
SU.g(deploy, "checkout", "-q", "--detach", "v0.181.363")
SU.release(origin, since)
cfg = copy.deepcopy(config.DEFAULTS)
cfg["client"]["state_dir"], cfg["workspace"]["deploy"] = str(state), str(deploy)
cfg["client"]["auto_update"] = True
s = Store(str(state / "coordinator.sqlite")); s.register_project("au", "AU", "p", "h", "1", str(tmp)); s.conn.close()
ops = SU.FakeOps(cfg, deploy)
up, m = SU.updater(cfg, ops, current="0.181.363")
m.update.latest = since
up._spawn = lambda: None
assert up.maybe_auto().get("ok")                        # by itself: nobody pressed anything
job = up.run_job()
print(json.dumps({"job": job, "read": read, "calls": ops.calls,
                  "at": SU.g(deploy, "describe", "--tags", "--exact-match")}))
'''


def test_363s_own_client_takes_364_with_no_hand_step(tmp_path):
    r = subprocess.run(["git", "-C", str(ROOT), "archive", f"v{BEFORE}", "foundry_client",
                        "foundry_coordinator", "foundry_platform", "foundry_router", "foundry_automation",
                        "foundry_training", "tests/__init__.py", "tests/client"], capture_output=True)
    if r.returncode:
        pytest.skip(f"no v{BEFORE} in this clone")
    tree, tmp = tmp_path / "t", tmp_path / "w"
    tree.mkdir(), tmp.mkdir()
    with tarfile.open(fileobj=io.BytesIO(r.stdout)) as t:
        t.extractall(tree, filter="data") if hasattr(tarfile, "data_filter") else t.extractall(tree)
    (tmp / "go.py").write_text(OLD_CLIENT, encoding="utf-8")
    r = subprocess.run([sys.executable, str(tmp / "go.py"), str(tree), str(tmp), SINCE], cwd=tree,
                       capture_output=True, text=True, encoding="utf-8", timeout=240,
                       env={**os.environ, "PYTHONPATH": str(tree), "PYTHONIOENCODING": "utf-8",
                            "FOUNDRY_CLIENT_CONFIG": str(tmp / "client.toml"), "APPDATA": str(tmp / "a")})
    assert r.returncode == 0, r.stdout + r.stderr
    got = json.loads(r.stdout.strip().splitlines()[-1])
    assert got["at"] == f"v{SINCE}" and got["read"] == [], got    # it asks for no signature
    assert got["job"]["phase"] == "verifying_client" and got["job"]["auto"] is True
    assert [c[0] for c in got["calls"]].count("restart_client") == 1


# ----------------------------------------------------------------------------- a Linux slot

@needs_git_bash
def test_a_linux_slots_image_goes_back_by_hand_only(host):  # noqa: F811
    slot_env(host, url=host.http.url)                             # since = the newer of the two releases
    built(host, fs(host, at=f"v{BEFORE}"))                        # .363's foundry-slot takes it as ever
    kept = (host.root / "slot.env").read_bytes()
    r = fs(host, rel=OLD, signers=KEY, since=REL)
    assert r.rc == 1 and f"v{OLD} is older than v{REL}, the first signed release" in r.text
    assert git(host.root / "image-src", "rev-parse", "HEAD") == host.commit
    assert (host.root / "slot.env").read_bytes() == kept and r.cmds("docker") == []
    r = fs(host, rel=OLD, signers=KEY, since=REL, FOUNDRY_ALLOW_UNVERIFIED="1")
    assert r.rc == 3 and "NOT VERIFIED" in r.text, r.text
    assert git(host.root / "image-src", "rev-parse", "HEAD") == host.old


# ----------------------------------------------------------------------------- a Windows slot

def _slot(tmp_path, shell, monkeypatch, text: str) -> Slot:
    for mod in (D62B, V355):
        monkeypatch.setattr(mod, "PS1", text)
    s = Slot(tmp_path, shell)
    assert s.text == _text(s.work)
    return s


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_a_windows_slot_goes_back_with_the_older_releases_own_installer(tmp_path, shell, monkeypatch):
    s = _slot(tmp_path, shell, monkeypatch, _at(f"v{BEFORE}", "install/slot.ps1"))
    r = s.run(rv=BEFORE, SAME="1")                                # the router is back: this file is its own
    assert r.returncode == 0 and "THIS ONE GOES ON" in r.stdout and "DIE:" not in r.stdout, r.stdout + r.stderr
    # and up: its own upgrade hands over to the newer release's installer, asking for no signature
    r = s.run(rv=SINCE, unattended=True)
    _ran(r, pins=True)
    assert _fetches(r, "SHA256SUMS.sig") == 0


@needs_ps
@pytest.mark.parametrize("shell", SHELLS)
def test_the_newer_installer_at_an_older_router(tmp_path, shell, monkeypatch):
    s = _slot(tmp_path, shell, monkeypatch, (ROOT / "install/slot.ps1").read_text(encoding="utf-8"))
    r = s.run(rv=BEFORE)
    assert r.returncode == 1 and f"older than v{SINCE}, the first release signed by the release key" in r.stdout, r.stdout + r.stderr
    assert "ROUTERS COPY RAN" not in r.stdout
    r = s.run(rv=BEFORE, FOUNDRY_ALLOW_UNVERIFIED="1")
    _ran(r, pins=True)
    assert "NOT VERIFIED" in r.stdout
    # the slot's own upgrade never goes back: its scripts are newer than the router
    (s.root / "bin" / ".release").write_text(SINCE, encoding="utf-8")
    r = s.run(rv=BEFORE, unattended=True, FOUNDRY_ALLOW_UNVERIFIED="1")
    _stopped(r, f"the router's release v{BEFORE} is not newer than this slot's v{SINCE}: nothing to upgrade "
                "(run install\\slot.ps1 -Repair by hand to repair it)", s)
