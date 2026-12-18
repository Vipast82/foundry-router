"""v0.181.335: the root causes of two flaky tests.

test_supervisor's "coordinator exited before reporting healthy": on Windows a replace onto a
file another process holds open fails with PermissionError, and the supervisor reads the pid
file every poll, so the coordinator's own pid-file write could kill it at start.
"""
import json
import os
import threading

import pytest

from foundry_coordinator import supervisor as SV


def _flaky_replace(monkeypatch, fails):
    # v0.181.356: the rename replace_retry goes through (foundry_platform.replace_file)
    real = SV._replace
    calls = {"n": 0}

    def fake(src, dst):
        calls["n"] += 1
        if calls["n"] <= fails:
            raise PermissionError(13, "held by a reader")
        return real(src, dst)
    monkeypatch.setattr(SV, "_replace", fake)
    return calls


def test_a_pid_file_write_survives_a_reader_holding_the_file(tmp_path, monkeypatch):
    calls = _flaky_replace(monkeypatch, 3)
    p = tmp_path / "coordinator.pid"
    rec = SV.write_pid_file(str(p))
    assert calls["n"] == 4
    assert json.loads(p.read_text(encoding="utf-8"))["pid"] == rec["pid"] == os.getpid()
    assert not [f for f in os.listdir(tmp_path) if f.endswith(".tmp")]


def test_a_replace_that_never_lands_raises_and_leaves_no_temp_file(tmp_path, monkeypatch):
    _flaky_replace(monkeypatch, 10 ** 6)
    tmp = tmp_path / "x.tmp"
    tmp.write_text("1", encoding="utf-8")
    with pytest.raises(PermissionError):
        SV.replace_retry(str(tmp), str(tmp_path / "x"), wait_s=0.05, step_s=0.01)
    assert not tmp.exists()


def test_the_pid_file_write_and_a_polling_reader_race_without_a_failure(tmp_path):
    """The real race, as the supervisor's health poll makes it (a reader opening the file
    in a tight loop) while the coordinator writes it again and again."""
    p = tmp_path / "coordinator.pid"
    SV.write_pid_file(str(p))
    stop = threading.Event()

    def reader():
        while not stop.is_set():
            SV.read_pid_file(str(p))
    t = threading.Thread(target=reader, daemon=True)
    t.start()
    try:
        for _ in range(300):
            SV.write_pid_file(str(p))
    finally:
        stop.set()
        t.join(5)
    assert SV.read_pid_file(str(p))["pid"] == os.getpid()


def test_the_coordinator_process_files_retry_too(tmp_path, monkeypatch):
    from foundry_coordinator import cli
    calls = _flaky_replace(monkeypatch, 2)
    pf = cli._ProcessFiles.__new__(cli._ProcessFiles)
    pf.SV = SV
    target = tmp_path / "coordinator.heartbeat"
    pf._write(str(target), "{}")
    assert target.read_text(encoding="utf-8") == "{}" and calls["n"] == 3


# ---- the main Studio slot while it reseeds (v0.181.335) ------------------------------

def test_a_main_sprint_waits_while_its_main_slot_reseeds(tmp_path):
    from foundry_coordinator import slot_pool as SP
    from foundry_coordinator import studio_host as SH
    from tests.coordinator.test_studio_host_v313 import Tracks, _P
    from types import SimpleNamespace
    from foundry_coordinator.store import Store
    store = Store(str(tmp_path / "c.sqlite"))
    store.approve("crash", "GP-1", [], "test")
    c = SimpleNamespace(store=store, tracks=Tracks(), clock=lambda: 1000.0)
    P = _P(main_slot="ws-studio")
    assert SH.reason(c, P, "GP-1", windows=False) == ""
    for step in ("checkout", "doctor"):            # a reseed's steps change: one text, one notice
        SP.set_reseed(store, "crash", "ws-studio", state="reseeding", detail=step)
        why = SH.hold(c, P, store.task("crash", "GP-1"), windows=False)
        assert why.startswith("needs a Studio:") and "ws-studio" in why and "reseeding" in why
    assert len([e for e in store.events("crash") if e["kind"] == "operator_notice"]) == 1
    assert SH.held(store.task("crash", "GP-1"))
    SP.set_reseed(store, "crash", "ws-studio", state="ready", detail="")
    assert SH.hold(c, P, store.task("crash", "GP-1"), windows=False) == ""
    assert SH.reason(c, P, "GP-1", windows=True) == ""


# ---- a seed whose commit fails leaves nothing behind (v0.181.335) --------------------

def test_a_seed_whose_commit_fails_can_be_run_again(tmp_path, monkeypatch):
    from pathlib import Path
    from foundry_coordinator import newgame as NG
    from tests.coordinator.test_newgame_v305 import _args, _env, git
    import subprocess
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    _env(monkeypatch, tmp_path)
    real = NG._git

    def failing(cwd, *args, **kw):
        if args and args[0] == "commit":
            raise NG.SeedError("git commit: a hook said no")
        return real(cwd, *args, **kw)
    monkeypatch.setattr(NG, "_git", failing)
    a = _args(tmp_path, bare.as_uri())
    with pytest.raises(NG.SeedError, match="nothing was kept"):
        NG.seed(a, say=lambda s: None)
    root = Path(a.dest)
    assert list(root.iterdir()) == []              # the clone was this command's own
    monkeypatch.setattr(NG, "_git", real)
    out = NG.seed(a, say=lambda s: None)
    assert git(Path(out["path"]), "log", "--format=%s").startswith("kit: initial v")


# ---- every [roblox] key the kit adapter reads has a control (v0.181.335) -------------

def test_every_key_the_kit_adapter_reads_has_a_settings_field():
    import re
    from pathlib import Path
    from foundry_automation import schema
    root = Path(__file__).resolve().parents[2]
    src = (root / "foundry_coordinator/projects/roblox/adapter.py").read_text(encoding="utf-8")
    keys = set(re.findall(r'self\.cfg\.get\(\s*"([a-z_0-9]+)"', src))
    keys |= set(re.findall(r'self\.cfg\[\s*"([a-z_0-9]+)"\s*\]', src))
    have = {f.key for f in schema.FIELDS}
    assert keys and not [k for k in sorted(keys) if f"roblox.{k}" not in have]
    by = {f.key: f for f in schema.FIELDS}
    for k in ("require_rule_amendment", "review_evidence_item_chars", "review_suite_lines"):
        assert by[f"animaluprising.{k}"].alias_of == f"roblox.{k}"
        assert by[f"roblox.{k}"].default == by[f"animaluprising.{k}"].default


def test_a_local_seed_whose_commit_fails_keeps_its_git_and_what_was_there(tmp_path, monkeypatch):
    from pathlib import Path
    from foundry_coordinator import newgame as NG
    from tests.coordinator.test_newgame_v305 import _args, _env, git
    _env(monkeypatch, tmp_path)
    repo = tmp_path / "Local"
    repo.mkdir()
    git(repo, "init", "-q")
    real = NG._git

    def failing(cwd, *args, **kw):
        if args and args[0] == "commit":
            raise NG.SeedError("git commit: a hook said no")
        return real(cwd, *args, **kw)
    monkeypatch.setattr(NG, "_git", failing)
    a = _args(tmp_path, str(repo), dest="")
    with pytest.raises(NG.SeedError, match="nothing was kept"):
        NG.seed(a, say=lambda s: None)
    assert sorted(p.name for p in repo.iterdir()) == [".git"]
    assert git(repo, "ls-files") == ""
    monkeypatch.setattr(NG, "_git", real)
    out = NG.seed(a, say=lambda s: None)
    assert git(Path(out["path"]), "log", "--format=%s").startswith("kit: initial v")
