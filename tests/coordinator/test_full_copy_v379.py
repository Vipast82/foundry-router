"""One machine holds the whole history of a game, the others the recent part (v0.181.379): a new slot's
first push, a workstation cloned without old files (git's partial clone), and the weekly check."""
from __future__ import annotations

import json
import os
import re
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from foundry_coordinator import full_copy as FC
from foundry_coordinator import slot_clean as SC, slot_trim as T
from foundry_coordinator import slots as SL
from tests.coordinator.slot_lab import DAY, NOW, Lab, bash, git
from tests.coordinator.test_slot_clean_v378 import clean, saves

DAYS = FC._days                                        # before conftest.py turns it off
pytestmark = pytest.mark.skipif(not bash(), reason="no bash")
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture()
def lab(tmp_path, monkeypatch):
    monkeypatch.setenv("FOUNDRY_BLENDER_DIR", str(tmp_path / "blender"))
    for k in ("LAB_FAIL", "LAB_BUSY", "LAB_SERVES"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(SL.time, "time", lambda: float(NOW))
    monkeypatch.setattr(SL, "_filled", set())
    monkeypatch.setattr(FC, "_seen", {})
    return Lab(tmp_path)


def server(lab, tmp_path) -> Path:
    """The project's git server, which can leave files out of a clone."""
    s = tmp_path / "server.git"
    git(tmp_path, "clone", "-q", "--bare", str(lab.ws), str(s))
    git(s, "config", "uploadpack.allowFilter", "true")
    git(s, "config", "uploadpack.allowAnySHA1InWant", "true")
    return s


def recent(lab, tmp_path) -> Path:
    ws = tmp_path / "ws2"
    git(tmp_path, "clone", "-q", "--filter=blob:none", "-b", "main", server(lab, tmp_path).as_uri(), str(ws))
    return ws


def missing(repo) -> int:
    return sum(x.startswith("?") for x in git(repo, "rev-list", "--objects", "--missing=print", "--all").splitlines())


def empty(lab) -> None:
    os.rename(lab.bare, str(lab.bare) + ".old")
    git(lab.root, "init", "-q", "--bare", "-b", "main", str(lab.bare))


def test_a_new_slot_gets_the_recent_history_and_works(lab):
    empty(lab)
    r = SL.push_game(lab.slot, str(lab.ws), lab.at(0), "refs/heads/slot/_keep")
    assert r.returncode == 0, r.stdout
    lab.fsck()
    got = set(git(lab.bare, "rev-list", "slot/_keep").split())
    assert lab.at(20) in got and lab.at(25) not in got and T.have(str(lab.bare), [lab.at(40)]) == set()
    # the next one is a plain push; a branch from before the slot's history starts arrives too
    c = lab.commit("next", {"src/n.lua": "1"}, NOW)
    assert SL.push_game(lab.slot, str(lab.ws), c, "refs/heads/slot/_keep").returncode == 0
    old = lab.branch("old", lab.at(41), NOW - 40 * DAY)
    assert SL.push_game(lab.slot, str(lab.ws), old, "refs/heads/slot/OLD-1").returncode == 0
    lab.fsck()
    assert lab.refs()["refs/heads/slot/OLD-1"] == old


def test_a_slot_with_something_in_it_and_a_young_game_get_a_plain_push(lab, monkeypatch):
    seen = []
    real = SL._git
    monkeypatch.setattr(SL, "_git", lambda cwd, *a, **k: seen.append(cwd) or real(cwd, *a, **k))
    assert SL.push_game(lab.slot, str(lab.ws), lab.at(0), "refs/heads/slot/_keep").returncode == 0
    assert seen == [str(lab.ws)] and not (lab.bare / "shallow").exists()
    empty(lab)
    SL._filled.clear()
    assert SL.push_game(lab.slot, str(lab.ws), lab.at(0), "refs/heads/slot/_keep", since=NOW - 400 * DAY).returncode == 0
    assert not (lab.bare / "shallow").exists() and len(git(lab.bare, "rev-list", "slot/_keep").split()) == 61


def test_a_game_nobody_changed_for_weeks_reaches_a_new_slot(lab):
    empty(lab)
    assert SL.push_game(lab.slot, str(lab.ws), lab.at(30), "refs/heads/slot/_keep").returncode == 0
    assert git(lab.bare, "rev-list", "slot/_keep").split() == [lab.at(30)]
    lab.fsck()


def test_a_workstation_without_old_files_pushes_to_a_slot_and_fetches_only_what_that_needs(lab, tmp_path):
    ws = recent(lab, tmp_path)
    before = missing(ws)
    assert before > 100 and FC.whole(str(ws)) is False and FC.whole(str(lab.ws)) is True
    empty(lab)
    r = SL.push_game(lab.slot, str(ws), git(ws, "rev-parse", "HEAD"), "refs/heads/slot/_keep")
    assert r.returncode == 0, r.stdout
    lab.fsck()
    after = missing(ws)
    assert 0 < after < before and before - after < 60               # the window's files, not all
    # a second push fetches nothing
    c = lab.commit("mine", {"src/m.lua": "1"}, NOW, cwd=ws)
    assert SL.push_game(lab.slot, str(ws), c, "refs/heads/slot/_keep").returncode == 0 and missing(ws) == after
    # an old file comes when it is read
    assert git(ws, "show", "HEAD~50:src/a.lua")


def test_what_the_push_needs_is_fetched_before_it_with_the_projects_own_access(lab, tmp_path, monkeypatch):
    ws = recent(lab, tmp_path)
    empty(lab)
    pushes = []
    real = SL._git

    def look(cwd, *a, **k):
        if a[:1] == ("push",):
            pushes.append(missing_from(cwd, a[-1].split(":")[0]))
        return real(cwd, *a, **k)

    def missing_from(cwd, rev):
        r = subprocess.run(["git", "-C", cwd, "rev-list", "--objects", "--missing=print", rev], capture_output=True, text=True)
        return [x for x in r.stdout.splitlines() if x.startswith("?")]
    monkeypatch.setattr(SL, "_git", look)
    assert SL.push_game(lab.slot, str(ws), git(ws, "rev-parse", "HEAD"), "refs/heads/slot/_keep").returncode == 0
    assert pushes == [[]]
    # the server is away: the push says so and nothing is sent
    git(ws, "config", "remote.origin.url", "file:///nowhere/at/all.git")
    old = git(ws, "rev-parse", "HEAD~45")
    r = SL.push_game(lab.slot, str(ws), old, "refs/heads/slot/OLD-2")
    assert r.returncode != 0 and "could not be fetched" in r.stdout.decode()
    assert "refs/heads/slot/OLD-2" not in lab.refs()


def test_the_clean_up_works_from_a_workstation_without_old_files(lab, tmp_path):
    ws = recent(lab, tmp_path)
    co = lab.checkout()
    own = lab.commit("only here", {"src/own.lua": "1"}, NOW - DAY, cwd=co)
    before = missing(ws)
    lab.ws = ws
    box = clean(lab, tmp_path)
    assert box["cut_done"] and box["commits"] == 1
    assert missing(ws) == before                                    # nothing downloaded to prove it
    lab.fsck()
    lab.fsck(co)
    [bundle] = saves(tmp_path).glob("*/commits.bundle")
    assert own in git(ws, "bundle", "list-heads", str(bundle))


def test_a_sprints_branch_without_its_files_here_is_whole_in_the_backup(lab, tmp_path):
    lab.branch("track/a", "main", NOW - 2 * DAY, {"src/one.lua": "1"})
    git(lab.ws, "checkout", "-q", "track/a")
    tip = lab.commit("two", {"src/one.lua": "2"}, NOW - DAY)
    git(lab.ws, "checkout", "-q", "main")
    git(lab.ws, "push", "-q", str(lab.bare), "track/a:refs/heads/slot/A-1")
    lab.checkout("game", "slot/A-1")
    full, ws = lab.ws, recent(lab, tmp_path)
    git(ws, "branch", "track/a", "origin/track/a")
    lab.ws = ws
    assert missing(ws) and clean(lab, tmp_path)["commits"] == 2
    [bundle] = saves(tmp_path).glob("*/commits.bundle")
    git(full, "branch", "-D", "track/a")
    git(full, "reflog", "expire", "--expire=now", "--all")
    git(full, "prune", "--expire=now")
    git(full, "fetch", "-q", str(bundle), "refs/saved/*:refs/saved/*")
    assert git(full, "show", f"{tip}:src/one.lua") == "2" and git(full, "show", f"{tip}~1:src/one.lua") == "1"
    git(full, "fsck", "--full")


def test_a_file_that_is_neither_here_nor_on_the_server_stops_the_clean_up(lab, tmp_path):
    ws = recent(lab, tmp_path)
    c = lab.commit("mine", {"src/m.lua": "mine"}, NOW - DAY, cwd=ws)
    lab.checkout()
    git(ws, "push", "-q", str(lab.bare), "main:refs/heads/slot/MINE-1")
    blob = git(ws, "rev-parse", f"{c}:src/m.lua")
    f = ws / ".git" / "objects" / blob[:2] / blob[2:]
    f.chmod(stat.S_IREAD | stat.S_IWRITE)
    f.unlink()
    before = lab.refs()
    lab.ws = ws
    box = clean(lab, tmp_path, ok=False)
    assert box["step"] == "prove" and "whole history" in box["why"] and lab.refs() == before


# ---------------------------------------------------------------- the weekly check

class Store:
    def __init__(self):
        self.m, self.events = {}, []

    def meta(self, k):
        return self.m.get(k)

    def set_meta(self, k, v):
        self.m[k] = v

    def event(self, pid, tid, kind, detail=None):
        self.events.append((kind, detail))


def coordinator(ws):
    c = SimpleNamespace(store=Store(), tracks=SimpleNamespace(is_track=lambda P: False), now=1000.0, logs=[])
    c.clock, c.log = lambda: c.now, c.logs.append
    P = SimpleNamespace(id="game", profile=SimpleNamespace(workspace=str(ws)))
    return c, P


def step(c, P, seconds=0):
    c.now += seconds
    return FC.tick(c, P, start=lambda f, args: f(*args))


def test_the_check_runs_once_a_week_and_tells_a_fault_once(lab, tmp_path, monkeypatch):
    monkeypatch.setattr(FC, "_days", lambda P: 7.0)
    c, P = coordinator(lab.ws)
    was = git(lab.ws, "count-objects", "-v")
    assert step(c, P) == [] and step(c, P, FC.SETTLE_S - 1) == []
    step(c, P, 2)                                                   # it runs
    [d] = step(c, P, 60)
    assert d["ok"] is True and FC.view(c.store, P)["whole"] is True and FC.view(c.store, P)["ok"] is True
    assert git(lab.ws, "count-objects", "-v") == was and not c.logs
    assert step(c, P, 6 * DAY) == [] and step(c, P, 60) == []
    blob = git(lab.ws, "rev-parse", "HEAD~30:src/a.lua")
    f = lab.ws / ".git" / "objects" / blob[:2] / blob[2:]
    f.chmod(stat.S_IREAD | stat.S_IWRITE)
    f.unlink()
    step(c, P, DAY)
    got = step(c, P, 60)
    assert [x.get("kind", "") for x in got] == ["", "full_copy"] and blob in got[0]["why"]
    v = FC.view(c.store, P)
    assert v["ok"] is False and v["last_ok"] < v["at"]
    step(c, P, DAY)                                                 # again a day later, without a second notice
    assert [x.get("kind", "") for x in step(c, P, 60)] == [""]
    assert [k for k, _ in c.store.events].count("operator_notice") == 1


def test_a_changed_byte_is_found(lab):
    blob = git(lab.ws, "rev-parse", "HEAD~30:docs/evidence/LAST/a.png")
    f = lab.ws / ".git" / "objects" / blob[:2] / blob[2:]
    f.chmod(stat.S_IREAD | stat.S_IWRITE)
    b = bytearray(f.read_bytes())
    b[len(b) // 2] ^= 0xFF
    f.write_bytes(bytes(b))
    assert blob in FC.check(str(lab.ws)) or "corrupt" in FC.check(str(lab.ws))


def test_a_copy_without_old_files_is_not_checked_until_it_is_whole(lab, tmp_path, monkeypatch):
    monkeypatch.setattr(FC, "_days", lambda P: 7.0)
    ws = recent(lab, tmp_path)
    c, P = coordinator(ws)
    step(c, P)
    step(c, P, FC.SETTLE_S + 1)
    assert step(c, P, 60) == [] and FC.view(c.store, P) == {"whole": False}
    # the two commands Fleet names, the second one first: every file is still away
    git(ws, "config", "--unset", "remote.origin.partialclonefilter")
    assert "files of the history are not here" in FC.check(str(ws))
    git(ws, "fetch", "-q", "--refetch", "--no-filter", "origin")
    assert FC.whole(str(ws)) is True and missing(ws) == 0 and FC.check(str(ws)) == ""


def test_a_shortened_copy_and_no_repository(lab, tmp_path):
    git(tmp_path, "clone", "-q", "--depth", "2", lab.ws.as_uri(), str(tmp_path / "short"))
    (tmp_path / "none").mkdir()
    assert FC.whole(str(tmp_path / "short")) is False and FC.whole(str(tmp_path / "none")) is None
    _, P = coordinator(tmp_path / "none")
    assert FC.view(Store(), P) == {}


def test_the_switch(monkeypatch, lab):
    from foundry_automation import schema
    assert schema.AUTOMATION_DEFAULTS["full_copy_check_days"] == 7
    f = schema.find_field("automation.full_copy_check_days")
    assert f and "0 = never" in schema._AUTO_DESC["full_copy_check_days"]
    monkeypatch.setattr(FC, "auto_get", lambda P, k: 0)
    monkeypatch.setattr(FC, "_days", DAYS)
    c, P = coordinator(lab.ws)
    step(c, P)
    step(c, P, 9 * DAY)
    assert step(c, P, 60) == [] and not c.store.events


@pytest.mark.skipif(os.name == "nt", reason="the slot host's own script")
def test_the_lane_store_borrows_a_shortened_copy(lab, tmp_path):
    text = (ROOT / "contrib" / "studio-slot" / "proxmox" / "setup-host.sh").read_text(encoding="utf-8")
    fn = re.search(r"(?ms)^lane_store\(\) \{.*?^\}", text).group(0)
    clean(lab, tmp_path)
    store = tmp_path / "lanes.git"
    r = subprocess.run(["bash", "-c", f'set -euo pipefail\nas_studio() {{ "$@"; }}\n{fn}\nlane_store "$1" "$2"', "-",
                        str(lab.bare), str(store)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    git(store, "fsck", "--full", "--no-dangling")
    assert git(store, "rev-parse", "main") == lab.at(0) and not list((store / "objects" / "pack").glob("*.pack"))


def test_the_board_says_which_copy_it_is(lab):
    from foundry_coordinator import control
    assert '["copy"] = full_copy.view(' in Path(control.__file__).read_text(encoding="utf-8")
    assert json.dumps(FC.view(Store(), coordinator(lab.ws)[1])) == '{"whole": true}'
