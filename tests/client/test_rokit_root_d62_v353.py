"""v0.181.353 (D62, review fix 1b): a Windows slot's lanes account keeps its Rokit home outside
its profile (ROKIT_ROOT, set in its user environment by account-setup.ps1). The lane agent's
toolchain and Lune jobs and the client's Rojo finder look in $ROKIT_ROOT/bin before
~/.rokit/bin; without ROKIT_ROOT (a Linux slot, AU) nothing changes."""
import os
import stat
import subprocess
import sys

import pytest

from foundry_client import components as C
from foundry_client import lane as L
from tests.client.test_client_w5 import cfg  # noqa: F401
from tests.client.test_lane_agent import git, wait

WIN = os.name == "nt"


def _tool(folder, name, log):
    """A stand-in program `name` in `folder` that writes its arguments and ROKIT_ROOT to log."""
    folder.mkdir(parents=True, exist_ok=True)
    py = folder / f"_{name}.py"
    py.write_text("import os, sys\n"
                  f"open({str(log)!r}, 'a', encoding='utf-8').write("
                  "' '.join(sys.argv[1:]) + '|' + os.environ.get('ROKIT_ROOT', '') + '\\n')\n",
                  encoding="utf-8")
    if WIN:
        f = folder / f"{name}.cmd"
        f.write_text(f'@"{sys.executable}" "{py}" %*\r\n', encoding="utf-8")
    else:
        f = folder / name
        f.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{py}" "$@"\n', encoding="utf-8")
        f.chmod(f.stat().st_mode | stat.S_IXUSR)
    return f


@pytest.fixture
def host(tmp_path):
    """A lane store for `pilot` whose commit has rokit.toml, and a LaneHost over it."""
    src = tmp_path / "src"
    src.mkdir()
    git(src, "init", "-q", "-b", "main")
    git(src, "config", "user.email", "t@example.com")
    git(src, "config", "user.name", "t")
    (src / "rokit.toml").write_text('[tools]\nlune = "lune-org/lune@0.8.9"\n', encoding="utf-8")
    git(src, "add", "rokit.toml")
    git(src, "commit", "-q", "-m", "first")
    root = tmp_path / "lanes"
    root.mkdir()
    subprocess.run(["git", "clone", "-q", "--bare", str(src), str(root / "pilot.git")], check=True)
    h = L.LaneHost(str(root), str(tmp_path / "state"), version="9.9.9")
    h.base = git(src, "rev-parse", "HEAD")
    return h


def test_without_rokit_root_the_tool_path_is_as_before(monkeypatch, tmp_path):
    monkeypatch.delenv("ROKIT_ROOT", raising=False)
    monkeypatch.setenv("PATH", "P1" + os.pathsep + "P2")
    assert L.LaneHost._tool_path() == os.pathsep.join(
        [os.path.expanduser("~/.rokit/bin"), "P1" + os.pathsep + "P2"])
    monkeypatch.setenv("ROKIT_ROOT", str(tmp_path / "home"))
    assert L.LaneHost._tool_path() == os.pathsep.join(
        [str(tmp_path / "home" / "bin"), os.path.expanduser("~/.rokit/bin"), "P1" + os.pathsep + "P2"])


def test_the_toolchain_job_finds_rokit_in_the_rokit_home(host, monkeypatch, tmp_path):
    """worktree-add's toolchain job (its entry point): rokit found in $ROKIT_ROOT/bin (first on
    the job's PATH), run with ROKIT_ROOT set, in the worktree."""
    home = tmp_path / "rokit-home"
    log = tmp_path / "rokit.log"
    _tool(home / "bin", "rokit", log)
    monkeypatch.setenv("ROKIT_ROOT", str(home))
    st = wait(host, host.start_job("pilot", "l1", "worktree-add", {"base": host.base, "checks": {}})
              ["run_id"])
    assert st["state"] == "done", st
    tc = [rid for rid, r in host._runs.items() if r["job"] == "toolchain"]
    assert len(tc) == 1
    st = wait(host, tc[0])
    assert st["rc"] == 0 and "LANE toolchain: rokit install --no-trust-check rc=0" in st["output"], st
    assert log.read_text(encoding="utf-8").splitlines() == ["install --no-trust-check|" + str(home)]


def test_rojo_is_found_in_the_rokit_home_first(cfg, monkeypatch, tmp_path):  # noqa: F811
    """The client's Rojo component (build): no rojo on PATH, ROKIT_ROOT's bin before
    ~/.rokit/bin; without ROKIT_ROOT, ~/.rokit/bin as before."""
    home, prof = tmp_path / "rokit-home", tmp_path / "profile"
    name = "rojo.exe" if WIN else "rojo"
    for d in (home / "bin", prof / ".rokit" / "bin"):
        d.mkdir(parents=True)
        (d / name).write_text("", encoding="utf-8")
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setenv("HOME", str(prof))
    monkeypatch.setenv("USERPROFILE", str(prof))
    cfg["components"]["rojo"].update(enabled=True, path="")
    monkeypatch.delenv("ROKIT_ROOT", raising=False)
    assert C.build(cfg)["rojo"].argv[0] == os.path.expanduser("~/.rokit/bin/" + name)
    assert os.path.expanduser("~").startswith(str(prof))
    monkeypatch.setenv("ROKIT_ROOT", str(home))
    assert C.build(cfg)["rojo"].argv[0] == os.path.join(str(home), "bin", name)
    # a rojo someone configured still wins
    cfg["components"]["rojo"]["path"] = sys.executable
    assert C.build(cfg)["rojo"].argv[0] == sys.executable
