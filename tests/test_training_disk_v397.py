"""v0.181.397: the dataset on a router whose disk fills up. Records of other machines are taken
in when they come; a full version is written at most every `prep_hours`, only with room for it,
and after the archive has had its turn; what a killed build leaves is removed."""

from __future__ import annotations

import json
import os
import time
from types import SimpleNamespace

import pytest

from foundry_router import storage, training_alerts, training_archive, training_lock, training_mirror
from foundry_router import training_prep as TP
from foundry_router import training_prep_worker as W
from foundry_router.config import DataRetentionConfig, TrainingCaptureConfig
from tests.test_training_prep import _args, _call, _capture
from tests.test_training_prep_retry_v335 import KV

GB = 10 ** 9


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A router with a capture store, a made-up disk (`free` in GB) and an archive destination."""
    st = _capture(tmp_path)
    cfg = SimpleNamespace(training_capture=TrainingCaptureConfig(archive_dir=str(tmp_path / "arc")),
                          data_retention=DataRetentionConfig(warn_free_gb=20, warn_used_pct=0))
    (tmp_path / "arc").mkdir()
    db = KV()
    db.path = str(tmp_path / "foundry.sqlite")
    db.events = []
    db.log_event = lambda *a: db.events.append(a)
    svc = SimpleNamespace(config_store=SimpleNamespace(config=cfg), db=db,
                          capture=SimpleNamespace(data_dir=tmp_path, store=st))
    disk = {"free": 500.0}
    monkeypatch.setattr(TP.shutil, "disk_usage",
                        lambda p: SimpleNamespace(total=1000 * GB, used=0, free=int(disk["free"] * GB)))
    monkeypatch.setattr(TP, "leave_out", lambda svc: {"at": 0})
    monkeypatch.setattr(TP, "moved_sessions", lambda svc, lo: [])
    # the archive copied a moment ago, so it is not its turn
    db[training_archive.KV] = json.dumps({"finished": time.time(), "errors": [], "ok": True})
    waiting = {"files": 0}
    monkeypatch.setattr(training_mirror, "status", lambda svc: {"waiting": dict(waiting)})
    w = SimpleNamespace(svc=svc, cfg=cfg.training_capture, st=st, disk=disk, waiting=waiting, dir=tmp_path,
                        base=TP._dirs(svc)["out"] / TP.NAME, db=db)
    w.status = lambda **kv: (tmp_path / "training" / "prep-status.json").write_text(json.dumps(kv))
    w.run = lambda *extra: W.main([*_args(tmp_path, st), *extra])
    yield w
    training_lock.release("prep")
    training_lock.release("archive")


def _version(w, name, mb=1, age=0.0):
    d = w.base / name
    d.mkdir(parents=True)
    (d / "train.jsonl").write_bytes(b"x" * (mb * 10 ** 6))
    t = time.time() - age
    os.utime(d, (t, t))
    return d


def _archived_ago(w, hours, errors=()):
    w.db[training_archive.KV] = json.dumps({"finished": time.time() - hours * 3600, "errors": list(errors)})


# ---- 1. records come in all day, a version is written once

def test_records_of_other_machines_are_taken_in_and_no_version_is_written_for_them(world):
    w = world
    assert w.run() == 0
    first = [v.name for v in TP.versions(w.base)]
    for hour in range(1, 24):                                       # a batch every hour
        w.waiting["files"] = 2
        p = TP.plan(w.svc, now=time.time() + hour * 3600)
        assert p == {"go": True, "build": False, "held": "", "known": True}, hour
    w.st.insert(_call("n1", "s9", 1, "new"))
    assert w.run("--take-in-only") == 0
    run = TP.status(w.svc)["run"]
    assert run["state"] == "done" and run["records"] == 1 and run["took_in_only"] is True
    assert [v.name for v in TP.versions(w.base)] == first            # taken in, not written out
    assert run["dataset"]["version"] == first[0] and run["built"] < run["finished"]
    w.waiting["files"] = 0
    assert TP.plan(w.svc)["go"] is False
    _archived_ago(w, -24)
    p = TP.plan(w.svc, now=time.time() + 25 * 3600)                  # and a day after the BUILD, not
    assert p["build"] is True                                        # after the last taking in
    assert w.run() == 0
    assert TP.status(w.svc)["run"]["dataset"]["conversations"] == 4  # what was taken in is in it


def test_the_router_starts_the_worker_with_what_the_plan_says(world, monkeypatch):
    w, seen = world, []
    assert w.run() == 0
    monkeypatch.setattr(TP.subprocess, "Popen", lambda cmd, **k: seen.append(cmd))
    TP.start(w.svc, False)
    st = json.loads((w.dir / "training" / "prep-status.json").read_text())
    assert "--take-in-only" in seen[0] and st["state"] == "running" and st["dataset"]["version"]
    built = st["built"]
    training_lock.release("prep")
    TP.start(w.svc)
    st = json.loads((w.dir / "training" / "prep-status.json").read_text())
    assert "--take-in-only" not in seen[1] and st["built"] == built and st["tried"] >= built


# ---- 2. the archive has its turn

def test_the_archive_goes_first_when_it_is_due(world):
    w = world
    assert w.run() == 0
    w.waiting["files"] = 1
    assert TP.plan(w.svc)["go"] is True
    _archived_ago(w, 25)
    assert training_archive.due(w.svc) is True
    assert TP.plan(w.svc) == {"go": False, "build": False, "held": "", "known": True}      # it would wait again


def test_a_low_disk_sends_older_versions_to_the_archive_before_a_build(world):
    w = world
    for i in range(5):
        _version(w, f"2026-12-2{i}", age=(5 - i) * 86400)
    w.disk["free"] = 15.0                                            # under the 20 GB of the warning
    _archived_ago(w, 0.5)
    assert training_archive.due(w.svc) is False                      # it ran a moment ago
    p = TP.plan(w.svc)
    assert p["build"] is False and "2 older dataset version(s) go to the archive" in p["held"]
    _archived_ago(w, 1.1)
    assert training_archive.due(w.svc) is True                       # not in 24 hours
    _archived_ago(w, 1.1, errors=["the share is away"])
    assert training_archive.due(w.svc) is False
    _archived_ago(w, 6.1, errors=["the share is away"])
    assert training_archive.due(w.svc) is True                       # one that fails: every six
    w.disk["free"] = 500.0
    assert training_archive.due(w.svc) is False                      # room enough: as before
    w.disk["free"] = 15.0
    w.cfg.prep_keep_versions = 5
    assert training_archive.due(w.svc) is False and TP.plan(w.svc)["build"] is True   # nothing to send


# ---- 3. what a killed build leaves

def test_unfinished_folders_go_and_nothing_else_does(world, monkeypatch):
    w = world
    v = _version(w, "2026-12-24", age=9 * 3600)
    old, busy = w.base / ".2026-12-24.tmp-811-1766500000", w.base / ".2026-12-24.tmp-812-1766500100"
    keep = [w.base / ".2026-12-24.tmp", w.base / "notes", w.base / ".2026-12-24.tmp-x-1", w.base / ".mine.tmp-1-2"]
    for d in (old, busy, *keep):
        d.mkdir()
        (d / "train.jsonl").write_bytes(b"x" * 1000)
    (w.base / ".2026-12-24.tmp-9-9").write_text("a file of that name")
    long_ago = time.time() - 2 * 3600
    for d in (old, *keep):
        os.utime(d / "train.jsonl", (long_ago, long_ago))
        os.utime(d, (long_ago, long_ago))
    monkeypatch.setattr(TP, "running", lambda: True)
    assert TP.tidy(w.svc) == [] and old.exists()                     # never while a build runs
    monkeypatch.setattr(TP, "running", lambda: False)
    assert training_lock.acquire("archive") and TP.tidy(w.svc) == []  # nor while the archive copies
    training_lock.release("archive")
    assert TP.tidy(w.svc) == [old.name]
    assert not old.exists() and busy.exists()                        # written to a moment ago: kept
    assert v.exists() and all(d.exists() for d in keep) and (w.base / ".2026-12-24.tmp-9-9").exists()
    assert any("unfinished dataset folder" in str(e) for e in w.db.events)


def test_a_build_that_fails_takes_its_own_folder_with_it(world, monkeypatch):
    from foundry_training import sessions
    w = world

    def full(*a, out_dir="", **kw):
        os.makedirs(out_dir)
        with open(os.path.join(out_dir, "train.jsonl"), "wb") as f:
            f.write(b"x" * 5000)
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(sessions, "export", full)
    assert w.run() == 1
    assert list(w.base.iterdir()) == []
    run = TP.status(w.svc)["run"]
    assert run["state"] == "error" and "No space left" in run["error"] and "built" not in run


def test_a_build_killed_while_writing_is_tried_once_more_and_then_waits(world):
    w, now = world, time.time()
    _version(w, "2026-12-23", age=30 * 3600)
    w.status(state="running", phase=TP.WRITING, started=now - 900, at=now - 600)
    assert TP.status(w.svc)["run"]["state"] == "stopped"
    assert TP.plan(w.svc, now=now)["build"] is False                 # not at once
    assert TP.plan(w.svc, now=now + 1800)["build"] is True           # one early try ...
    w.db[TP.ERROR_KEY] = "1"
    for hour in range(1, 23):                                        # ... not one every hour
        assert TP.plan(w.svc, now=now + hour * 3600)["build"] is False, hour
    _archived_ago(w, -24)
    assert TP.plan(w.svc, now=now + 25 * 3600)["build"] is True


def test_a_run_killed_while_reading_carries_on_without_a_new_version(world):
    w = world
    _version(w, "2026-12-24", age=3600)                              # today's is there
    w.status(state="running", phase="reading", started=time.time(), at=time.time())
    assert TP.plan(w.svc) == {"go": True, "build": False, "held": "", "known": True}


# ---- 4. room

def test_no_build_without_room_for_a_version_and_a_margin(world, monkeypatch):
    w = world
    _version(w, "2026-12-22", mb=40, age=48 * 3600)
    assert TP.needs(w.base) == TP.MARGIN + int(40 * 10 ** 6 * 1.1)
    w.disk["free"] = TP.needs(w.base) / GB + 0.001
    assert TP.plan(w.svc)["build"] is True
    w.disk["free"] = TP.needs(w.base) / GB - 0.001
    w.waiting["files"] = 1
    p = TP.plan(w.svc)
    assert p["go"] is True and p["build"] is False and "2.2 GB on the router" in p["held"]   # still taken in
    assert TP.page(w.svc)["held"] == p["held"]
    monkeypatch.setattr(TP.subprocess, "Popen", lambda *a, **k: pytest.fail("a worker was started"))
    out = TP.start(w.svc)                                            # by hand: refused, and said why
    assert "no new dataset version is written" in out["refused"] and training_lock.holder() == ""
    w.disk["free"] = 0.4
    p = TP.plan(w.svc)
    assert p["go"] is False and p["held"]                            # hardly any room: not even that


def test_the_owner_is_told_while_a_build_is_held(world, monkeypatch):
    w, said = world, []
    monkeypatch.setattr(training_alerts, "raise_", lambda svc, key, *a, **k: said.append(("raise", key)))
    monkeypatch.setattr(training_alerts, "resolve", lambda svc, key, why: said.append(("resolve", key)))
    w.disk["free"] = 1.5
    assert "prep_held" in training_alerts.check(w.svc) and ("raise", "training:prep_held") in said
    said.clear()
    w.disk["free"] = 500.0
    assert "prep_held" not in training_alerts.check(w.svc) and ("resolve", "training:prep_held") in said


# ---- the day of 2026-12-24, hour by hour

def test_a_full_day_of_records_leaves_one_new_version_and_the_archive_ran(world, monkeypatch):
    """The hourly pass as main.py makes it, with a batch waiting at every hour."""
    w, now, did = world, time.time(), []
    _version(w, "2026-12-23", age=25 * 3600)
    _archived_ago(w, 20)

    def start(svc, build=True):
        did.append("build" if build else "take in")
        w.status(state="done", finished=clock[0], built=clock[0] if build else TP._built(svc, TP.status(svc)["run"]),
                 building=build, tried=clock[0] if build else TP._tried(TP.status(svc)["run"]))

    def archive(svc):
        did.append("archive")
        w.db[training_archive.KV] = json.dumps({"finished": clock[0], "errors": []})
    clock = [now]
    for hour in range(24):
        clock[0] = now + hour * 3600
        w.waiting["files"] = 1
        TP.tidy(w.svc, clock[0])
        todo = TP.plan(w.svc, clock[0])
        if todo["go"]:
            start(w.svc, todo["build"])
        if training_archive.due(w.svc, clock[0]):
            archive(w.svc)
    assert did.count("build") == 1 and did.count("archive") == 1
    assert did.count("take in") == 22 and len(did) == 24


def test_the_loop_the_route_and_the_page_use_it():
    from pathlib import Path
    root = Path(TP.__file__).parent
    loop = (root / "main.py").read_text(encoding="utf-8")
    at = loop.index("training_prep.tidy, self")
    assert at < loop.index("training_prep.plan, self") < loop.index('training_prep.start, self, todo["build"])')
    assert "training_prep.page, svc" in (root / "ui" / "routes.py").read_text(encoding="utf-8")
    page = (root / "ui" / "static" / "index.html").read_text(encoding="utf-8")
    assert "p.held ? " in page and "esc(p.held)" in page and "r.built ? when(r.built)" in page and "p.failed ?" in page


def test_low_now_reads_the_warning_setting(world):
    world.disk["free"] = 5.0
    assert "GB free" in storage.low_now(world.svc)
    world.disk["free"] = 500.0
    assert storage.low_now(world.svc) == "" and storage.low_now(SimpleNamespace()) == ""


def test_taking_records_in_does_not_end_the_alert_of_a_failed_build(world, monkeypatch):
    w, said, now = world, [], time.time()
    monkeypatch.setattr(training_alerts, "raise_", lambda svc, key, *a, **k: said.append(("raise", key)))
    monkeypatch.setattr(training_alerts, "resolve", lambda svc, key, why: said.append(("resolve", key)))
    w.status(state="done", finished=now, built=now - 90000, tried=now - 3000, took_in_only=True)
    training_alerts.check(w.svc, now)
    assert ("resolve", "training:prep_error") not in said
    w.status(state="done", finished=now, built=now, tried=now - 3000)
    training_alerts.check(w.svc, now)
    assert ("resolve", "training:prep_error") in said


def test_a_failed_taking_in_is_no_failed_build(world, monkeypatch):
    """Neither a second version for it, nor a build that waits because of it."""
    w, now = world, time.time()
    w.status(state="error", building=False, finished=now, error_ts=now, built=now - 3600, tried=now - 3660)
    _archived_ago(w, -20)
    p = TP.plan(w.svc, now=now + 7200)
    assert p["build"] is False and not w.db.kv_get(TP.ERROR_KEY)
    assert TP.plan(w.svc, now=now + 23.5 * 3600)["build"] is True    # a day after the build
    # what the worker and the router write down about such a run
    assert w.run() == 0
    monkeypatch.setattr(training_mirror, "ingest", lambda *a, **k: 1 / 0)
    assert w.run("--take-in-only", "--incoming", str(w.dir / "training" / "incoming")) == 1
    run = TP.status(w.svc)["run"]
    assert run["state"] == "error" and run["building"] is False and run["built"] and not TP._failed(w.svc, run)
    monkeypatch.setattr(TP, "leave_out", lambda svc: 1 / 0)
    assert "could not be read" in TP.start(w.svc, False)["refused"]
    run2 = TP.status(w.svc)["run"]
    assert run2["building"] is False and run2["built"] == run["built"] and not w.db.kv_get(TP.ERROR_KEY)
    assert "could not be read" in TP.start(w.svc)["refused"]
    assert TP._failed(w.svc, TP.status(w.svc)["run"])                # a build that was refused is one


@pytest.mark.parametrize("ok", [True, False])
def test_an_archive_that_is_due_at_every_pass_takes_turns(world, ok):
    w, now, did = world, time.time(), []
    w.cfg.archive_hours = 1
    _archived_ago(w, 2)
    w.status(state="done", building=False, finished=now - 1800, built=now - 1800, tried=now - 1900)
    w.waiting["files"] = 1
    for hour in range(8):
        t = now + hour * 3600
        if TP.plan(w.svc, t)["go"]:
            did.append("take in")
            w.status(state="done", building=False, finished=t, built=now - 1800, tried=now - 1900)
        if training_archive.due(w.svc, t):
            did.append("archive")
            w.db[training_archive.KV] = json.dumps({"finished": t, "errors": [] if ok else ["away"]})
    assert did.count("take in") >= 4 and did.count("archive") >= 4


def test_an_archive_on_demand_only_holds_no_build(world):
    w = world
    for i in range(5):
        _version(w, f"2026-12-2{i}", age=(5 - i) * 86400)
    w.disk["free"], w.cfg.archive_hours = 15.0, 0
    assert training_archive.due(w.svc) is False
    assert TP.plan(w.svc)["build"] is True                           # room for one: it is made
    w.disk["free"] = 1.5
    assert "are free" in TP.plan(w.svc)["held"]


def test_the_alert_of_a_held_build_stays_while_the_archive_works(world, monkeypatch):
    w, said = world, []
    monkeypatch.setattr(training_alerts, "raise_", lambda svc, key, *a, **k: said.append(("raise", key)))
    monkeypatch.setattr(training_alerts, "resolve", lambda svc, key, why: said.append(("resolve", key)))
    w.disk["free"] = 1.5
    assert training_lock.acquire("archive")
    assert TP.plan(w.svc)["go"] is False
    training_alerts.check(w.svc)
    assert ("raise", "training:prep_held") in said and ("resolve", "training:prep_held") not in said
    training_lock.release("archive")
    said.clear()
    monkeypatch.setattr(storage, "touches_training", lambda: True)   # not looked at: nothing is said
    training_alerts.check(w.svc)
    assert not [x for x in said if x[1] == "training:prep_held"]


def test_a_build_that_never_finishes_is_told_after_its_second_try(world, monkeypatch):
    w, said, now = world, [], time.time()
    monkeypatch.setattr(training_alerts, "raise_", lambda svc, key, sev, title, *a, **k: said.append((key, title)))
    monkeypatch.setattr(training_alerts, "resolve", lambda svc, key, why: said.append((key, "resolved")))
    w.status(state="done", building=False, finished=now, built=now - 90000, tried=now - 3000)
    training_alerts.check(w.svc, now)
    assert not [x for x in said if x[0] == "training:prep_error"]
    w.db[TP.ERROR_KEY] = "1"
    training_alerts.check(w.svc, now)
    assert ("training:prep_error", "Training dataset build did not finish") in said
    said.clear()
    w.status(state="error", building=False, finished=now, error_ts=now, built=now, tried=now - 60, error="locked")
    training_alerts.check(w.svc, now)
    assert ("training:prep_error", "Taking in training records failed") in said


def test_the_worker_looks_at_the_disk_again(world, monkeypatch):
    """What it took in used room, and a first build has no size to go by."""
    w = world
    w.disk["free"] = 1.9                                             # less than the margin
    assert w.run() == 1
    run = TP.status(w.svc)["run"]
    assert "no new dataset version is written" in run["error"] and run["records"] == 5
    assert TP.versions(w.base) == []
    # and while it writes: the disk fills up after the first session
    w.disk["free"] = 50.0
    real, calls = TP._free_at, []

    def shrinking(p):
        calls.append(p)
        return real(p) if len(calls) == 1 else int(0.5 * GB)
    monkeypatch.setattr(TP, "_free_at", shrinking)
    assert w.run() == 1
    assert "stopped while the version was written" in TP.status(w.svc)["run"]["error"]
    assert list(w.base.iterdir()) == []                              # nothing of it stays
    monkeypatch.setattr(TP, "_free_at", real)
    assert w.run() == 0 and len(TP.versions(w.base)) == 1


def test_the_last_size_counts_when_the_versions_were_moved_away(world):
    w = world
    w.status(state="done", finished=1.0, built=1.0, tried=1.0,
             dataset={"files": {"train.jsonl": 6 * GB, "validation.jsonl": GB}})
    w.base.mkdir(parents=True, exist_ok=True)
    (w.base / "LATEST").write_text("2026-12-20", encoding="utf-8")       # stays when versions are moved
    assert TP.needs(w.base) < TP.MARGIN + 100
    w.disk["free"] = 9.0
    assert "needs 9.8 GB" in TP.plan(w.svc)["held"]
    w.disk["free"] = 10.0
    assert TP.plan(w.svc)["build"] is True


def test_with_builds_by_hand_only_nothing_is_held(world):
    world.cfg.prep_hours, world.disk["free"] = 0, 0.1
    assert TP.plan(world.svc) == {"go": False, "build": False, "held": "", "known": True}


def test_unfinished_folders_go_with_builds_by_hand_only_too(world):
    """prep_hours 0 makes no version; what a killed build left is removed all the same."""
    w = world
    w.cfg.prep_hours = 0
    old = w.base / ".2026-12-24.tmp-811-1766500000"
    old.mkdir(parents=True)
    (old / "train.jsonl").write_bytes(b"x")
    long_ago = time.time() - 2 * 3600
    os.utime(old / "train.jsonl", (long_ago, long_ago))
    os.utime(old, (long_ago, long_ago))
    assert TP.tidy(w.svc) == [old.name] and not old.exists() and not TP.plan(w.svc)["go"]


def test_a_rename_that_fails_leaves_no_folder(world, monkeypatch):
    w = world
    monkeypatch.setattr(W.os, "rename", lambda *a: (_ for _ in ()).throw(OSError(28, "No space left")))
    assert w.run() == 1 and list(w.base.iterdir()) == []


def test_verified_versions_leave_before_the_copy(world, monkeypatch):
    """A file that cannot be copied does not keep the ones that are there already."""
    w, order = world, []
    monkeypatch.setattr(training_archive, "_prune_versions", lambda *a: order.append("prune") or ["2026-12-20"])

    def copy(*a):
        order.append("copy")
        raise OSError("train.jsonl: no space")
    monkeypatch.setattr(training_archive, "_copy_datasets", copy)
    from foundry_router import training_vault
    monkeypatch.setattr(training_vault, "current_id", lambda *a: ("id", ""))
    monkeypatch.setattr(training_vault, "Vault", lambda *a, **k: None)
    w.cfg.archive_capture = w.cfg.archive_prepared = False
    out = training_archive.run(w.svc)
    assert order == ["prune", "copy"] and out["datasets"]["versions_removed_locally"] == ["2026-12-20"]
    assert any("no space" in e for e in out["errors"])


def test_the_page_tells_a_failed_build_from_a_run_that_took_records_in(world):
    w, now = world, time.time()
    w.status(state="done", building=False, took_in_only=True, finished=now, built=now - 90000, tried=now - 3000)
    assert TP.page(w.svc)["failed"] is True
    w.status(state="done", building=False, took_in_only=True, finished=now, built=now - 3000, tried=now - 3100)
    assert TP.page(w.svc)["failed"] is False
