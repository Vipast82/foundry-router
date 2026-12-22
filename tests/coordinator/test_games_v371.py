"""v0.181.371: what the coordinator's heartbeat says about each game: the kit version of its
checkout, and when the coordinator last pushed it (the router syncs the LAN copy then)."""
import json
import os
import subprocess
from types import SimpleNamespace

import pytest

from foundry_coordinator import kit_upgrade as KU
from foundry_coordinator import newgame as NG
from foundry_coordinator import pushjob
from foundry_coordinator.adapters import git as G


def _lock(repo, text):
    p = repo / NG.LOCK_REL
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    os.utime(p, ns=(1, _lock.n))
    _lock.n += 10 ** 9


_lock.n = 10 ** 18


def test_the_kit_version_of_a_checkout(tmp_path):
    repo = tmp_path / "game"
    with pytest.raises(FileNotFoundError):
        KU.version_on_disk(repo)                       # no checkout: not known
    repo.mkdir()
    assert KU.version_on_disk(repo) == ""              # AU: not on the kit
    _lock(repo, json.dumps({"version": "1.4.0"}))
    assert KU.version_on_disk(repo) == "1.4.0"
    _lock(repo, json.dumps({"version": "1.5.0"}))
    assert KU.version_on_disk(repo) == "1.5.0"         # read again once it changed
    for bad in ("{", json.dumps({"version": "x y"}), json.dumps({})):
        _lock(repo, bad)
        with pytest.raises(Exception):
            KU.version_on_disk(repo)


def _git(path, *a):
    r = subprocess.run(["git", "-C", str(path), *a], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def _repo(tmp_path):
    bare, ws = tmp_path / "remote.git", tmp_path / "ws"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(ws)], check=True)
    _git(ws, "config", "user.email", "t@t")
    _git(ws, "config", "user.name", "t")
    (ws / "a").write_text("1", encoding="utf-8")
    _git(ws, "add", "a")
    _git(ws, "commit", "-qm", "one")
    _git(ws, "remote", "add", "origin", str(bare))
    return bare, ws


def test_a_push_is_noted_only_when_it_worked(tmp_path, monkeypatch):
    from foundry_coordinator.control import ControlChannel
    monkeypatch.setattr(G, "PUSHES", {})
    bare, ws = _repo(tmp_path)
    w = G.Workspace(str(ws))
    with pytest.raises(G.GitError):
        w.push("nowhere", "main")
    assert G.PUSHES == {}
    w.push("origin", "main")
    assert G.PUSHES[str(ws)]["branch"] == "main"
    c = SimpleNamespace(projects={"g": SimpleNamespace(profile=SimpleNamespace(workspace=str(ws))),
                                  "h": SimpleNamespace(profile=SimpleNamespace(workspace="x"))})
    got = ControlChannel._pushes(SimpleNamespace(c=c))
    assert list(got) == ["g"] and got["g"]["ts"] == G.PUSHES[str(ws)]["ts"]


def test_a_push_in_chunks_is_noted_at_its_end(tmp_path, monkeypatch):
    monkeypatch.setattr(G, "PUSHES", {})
    bare, ws = _repo(tmp_path)
    w = G.Workspace(str(ws))
    head = w.head()
    job = pushjob.start(w, "origin", "main", head, {"have": [], "base": None}, 1,
                        run_in_thread=False)
    assert job["state"] == "done", job
    assert _git(bare, "rev-parse", "main") == head and str(ws) in G.PUSHES
    pushjob.clear(w, "origin", "main")
