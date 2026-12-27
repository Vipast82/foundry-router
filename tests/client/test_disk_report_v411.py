"""v0.181.411, foundry_client/disk.py: what takes the room on this computer, on made-up folders."""
import json
import os
import subprocess
import threading

import pytest

from foundry_client import disk


def put(path, size):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return path


def link(at, to):
    """A folder link: a junction on Windows (it needs no rights there)."""
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(at), str(to)], check=True, capture_output=True)
    else:
        os.symlink(to, at, target_is_directory=True)


@pytest.fixture
def pc(tmp_path):
    game, home, state = tmp_path / "games" / "Reef", tmp_path / "home", tmp_path / "state"
    put(game / "src" / "a.lua", 1000)
    put(game / ".git" / "objects" / "p", 5000)
    put(game / ".tracks" / "go1" / "src" / "a.lua", 700)
    put(game / ".tracks" / "go1" / "deep" / "er" / "b", 300)
    (game / ".tracks" / "empty").mkdir()
    link(game / ".tracks" / "go1" / "linked", game / ".git")
    link(game / ".tracks" / "whole", game / ".git")
    other = tmp_path / "elsewhere" / "Reef-lab"
    put(other / "x", 40)
    for n, at in (("go1", game / ".tracks" / "go1"), ("lab", other), ("gone", tmp_path / "gone")):
        (game / ".git" / "worktrees" / n).mkdir(parents=True)
        (game / ".git" / "worktrees" / n / "gitdir").write_text(f"{at}/.git\n")
    put(state / "coordinator.sqlite", 100)
    put(state / "coordinator.sqlite-wal", 11)
    put(state / "update_backups" / "j1" / "coordinator.sqlite", 90)
    put(state / "log.txt", 5)
    put(home / ".local" / "share" / "kilo" / "kilo.db", 60)
    put(home / ".foundry-training" / "raw", 70)
    put(home / "appdata" / "Docker" / "wsl" / "disk" / "docker_data.vhdx", 80)
    cfg = {"client": {"state_dir": str(state)}, "workspace": {"game": str(game), "projects": {
        "a": {"game": str(game)}, "b": {"game": str(tmp_path / "none")}}}}
    return cfg, home, {"LOCALAPPDATA": str(home / "appdata")}, state


def report(pc, clock=lambda: 1000.0, **kw):
    cfg, home, env, state = pc
    return disk.DiskReport(lambda: cfg, lambda: str(state), threading.Event(), clock, home=str(home), env=env, **kw)


def look(r):
    r.look()
    for t in r.lookers.values():
        t.join(20)


def test_each_thing_is_counted_once_and_no_link_is_followed(pc):
    r = report(pc)
    got = {i["key"]: i["bytes"] for i in r.walk()["items"]}
    git = got.pop("git/Reef")
    assert 5000 < git < 6000                                      # (git's notes about its worktrees are in it)
    state = got.pop("state")
    assert state == 5 + 11                                        # its other files; the -wal is there as well
    assert got == {"game/Reef": 1000, "tracks/Reef/go1": 1000, "checkout/Reef/Reef-lab": 40,
                   "state/coordinator.sqlite": 111, "state/update_backups": 90, "kilo/db": 60, "training": 70,
                   "docker/disk": 80}


def test_the_heartbeat_has_the_room_of_now_and_the_walk_of_today(pc):
    r = report(pc)
    assert r.beat() == []                                         # it waits for no disk
    look(r)
    d, = r.beat()
    assert d["items"] == [] and 0 < d["free"] <= d["total"] and d["at"] == 1000.0     # before the first walk
    r.walk()
    d, = r.beat()
    assert len(d["items"]) == 10 and "disk" not in d["items"][0]
    again = report(pc)                                            # after a restart
    look(again)
    assert again.beat()[0]["items"] == d["items"]
    from foundry_router.disks import clean_report
    kept, = clean_report(json.loads(json.dumps(r.beat())), 2000.0)
    assert kept["items"] == d["items"]                            # the router takes it as it is


def test_what_cannot_be_read_is_said(pc, monkeypatch):
    real = os.scandir

    def scandir(p):
        if str(p).endswith(("er", ".foundry-training")):
            raise PermissionError(13, "no")
        return real(p)
    monkeypatch.setattr(disk.os, "scandir", scandir)
    got = {i["key"]: i for i in report(pc).walk()["items"]}
    assert got["tracks/Reef/go1"]["bytes"] is None and "1 folders or files" in got["tracks/Reef/go1"]["error"]
    assert got["training"]["bytes"] is None and "PermissionError" in got["training"]["error"]
    assert got["game/Reef"]["bytes"] == 1000


def test_once_a_day_and_never_two_at_once(pc):
    now = [1e9]
    r = report(pc, clock=lambda: now[0])
    walks, go = [], threading.Event()

    def walk():
        walks.append(now[0])
        go.wait(20)
        r.last = {"at": now[0], "items": []}
    r.walk = walk
    assert not r.maybe_start()                                    # not in the first minutes after a start
    now[0] += disk.FIRST_S
    assert r.maybe_start()
    now[0] += 9 * 3600
    assert not r.maybe_start()                                    # it is still at it
    go.set()
    r.thread.join(20)
    now[0] += 3600
    assert not r.maybe_start()
    now[0] += disk.DAY
    assert r.maybe_start()
    r.thread.join(20)
    assert len(walks) == 2


def test_a_walk_that_failed_waits_and_a_stop_ends_it(pc):
    said = []
    now = [1e9]
    r = report(pc, clock=lambda: now[0], event=lambda *a: said.append(a))
    r.next = 0
    r.cfg_fn, r.look = lambda: 1 / 0, lambda: None
    assert r.maybe_start()
    r.thread.join(20)
    assert "could not be measured" in said[0][1] and not r.maybe_start()
    stop = threading.Event()
    stop.set()
    for i in range(disk.REST_EVERY + 1):
        put(pc[1] / "many" / str(i), 1)
    with pytest.raises(disk.Stopped):
        disk.measure(str(pc[1] / "many"), stop=stop)


def test_a_broken_file_of_last_time_is_none(pc):
    (pc[3] / "disk-report.json").write_text('{"at": "x", "items": [7]}')
    assert report(pc).last == {}
    (pc[3] / "disk-report.json").write_text('{"at": "x", "items": []}')
    r = report(pc, clock=lambda: 1e9)
    r.next = 0
    assert r.maybe_start()
    r.thread.join(20)


def test_nothing_set_up_yet(tmp_path):
    r = disk.DiskReport(lambda: {}, lambda: str(tmp_path), threading.Event(), home=str(tmp_path / "h"), env={})
    assert r.walk()["items"] == []
    look(r)
    assert len(r.beat()) == 1


def test_a_disk_that_does_not_answer_holds_up_no_heartbeat(pc, monkeypatch):
    now, go = [1e9], threading.Event()
    r = report(pc, clock=lambda: now[0])
    r.last = {"at": now[0], "items": [{"key": "training", "label": "T", "bytes": 5, "at": 1.0, "disk": "Z:" if os.name == "nt" else "/z"}]}
    real = disk.shutil.disk_usage
    monkeypatch.setattr(disk.shutil, "disk_usage", lambda p: go.wait(20) and real(".") if str(p)[:2].lower() in ("z:", "/z") else real(p))
    for _ in range(3):
        now[0] += 61
        r.look()
        for w, t in list(r.lookers.items()):
            if str(w)[:2].lower() not in ("z:", "/z"):
                t.join(20)
        d, = r.beat()
        assert d["at"] == now[0] and [i["key"] for i in d["items"]] == ["training"]
    assert len([t for t in threading.enumerate() if t.name == "foundry-client-room"]) == 1      # one waits, not three
    go.set()


@pytest.mark.skipif(os.name != "nt", reason="Windows' own limit for a path")
def test_a_very_long_path_is_counted(tmp_path):
    deep = disk._long(str(tmp_path / "deep"))
    at = deep
    for _ in range(12):
        at = os.path.join(at, "n" * 30)
    os.makedirs(at)
    with open(os.path.join(at, "f"), "wb") as f:
        f.write(b"x" * 5000)
    try:
        assert disk.measure(str(tmp_path / "deep")) == (5000, 0)
    finally:
        os.unlink(os.path.join(at, "f"))
        while at != deep:
            os.rmdir(at)
            at = os.path.dirname(at)


def test_checkouts_inside_the_game_and_of_one_name(pc, tmp_path):
    cfg = pc[0]
    game = tmp_path / "games" / "Reef"
    for n, at in (("in", game / ".wt" / "lab"), ("x1", tmp_path / "p" / "lab"), ("x2", tmp_path / "q" / "lab")):
        put(at / "f", 10)
        (game / ".git" / "worktrees" / n).mkdir()
        (game / ".git" / "worktrees" / n / "gitdir").write_text(f"{at}/.git\n")
    got = [i for i in report(pc).walk()["items"] if i["key"].startswith("checkout/Reef/lab")]
    assert len({i["key"] for i in got}) == 3 and [i.get("part") for i in got] == [True, None, None]
    assert cfg["workspace"]["game"] == str(game)
