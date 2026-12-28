"""v0.181.414, foundry_client/cleanup.py: old copies of the coordinator's database, on made-up folders."""
import json
import os
import sqlite3
import threading
from types import SimpleNamespace

import pytest

from foundry_client import cleanup, config, relay, selfupdate
from tests.client.test_disk_report_v411 import link


def copy(state, n, name="", good=True):
    """The copy that the update of day `n` made."""
    d = state / "update_backups" / (name or f"202703{n:02d}-101112-abc{n:03d}")
    d.mkdir(parents=True)
    f = d / "coordinator.sqlite"
    if good:
        c = sqlite3.connect(f)
        c.execute("CREATE TABLE t (a)")
        c.executemany("INSERT INTO t VALUES (?)", [("x" * 500,)] * 200)
        c.commit()
        c.close()
    else:
        f.write_bytes(b"not a database at all" * 200)
    os.utime(f, (1000.0 * n, 1000.0 * n))
    return d


class Pc:
    def __init__(self, state, on=False, keep=2):
        self.state, self.busy, self.t, self.said, self.broken = state, False, 1e6, [], set()
        self.cfg = {"client": {"clean_update_backups": on, "keep_update_backups": keep}}
        self.stop = threading.Event()
        self.c = self.new()

    def new(self):
        return cleanup.Cleanup(lambda: self.cfg, lambda: str(self.state), lambda: self.busy, self.stop,
                               lambda: self.t, event=lambda k, t: self.said.append(t),
                               broken_fn=lambda: self.broken)

    def names(self):
        return sorted(p.name[6:8] for p in (self.state / "update_backups").iterdir())

    def rows(self):
        return {r["name"]: r for r in self.c.look()["rows"]}


@pytest.fixture
def pc(tmp_path):
    for n in (1, 2, 3, 4):
        copy(tmp_path, n)
    return Pc(tmp_path)


def test_off_as_delivered_and_the_list_says_what_would_go(pc):
    assert config.DEFAULTS["client"]["clean_update_backups"] is False
    assert config.DEFAULTS["client"]["keep_update_backups"] == 2
    got = pc.c.once()
    assert pc.names() == ["01", "02", "03", "04"] and pc.said == []
    assert [(r["name"][6:8], r["go"]) for r in got["rows"]] == [("02", True), ("01", True), ("04", False), ("03", False)]
    assert all(r["bytes"] > 50_000 and r["why"] for r in got["rows"])
    beat = pc.c.beat()[0]
    assert beat["on"] is False and beat["keep"] == 2 and len(beat["rows"]) == 4 and beat["more"] == 0


def test_on_it_keeps_the_newest_and_says_each_removal(pc):
    pc.cfg["client"]["clean_update_backups"] = True
    got = pc.c.once()
    assert pc.names() == ["03", "04"] and len(pc.said) == 2 and all(t.startswith("removed the old update copy") for t in pc.said)
    assert [r["go"] for r in got["rows"]] == [False, False]
    assert pc.c.beat()[0]["cleaned"]["n"] == 2
    assert pc.new().cleaned["n"] == 2                              # known after a restart as well
    pc.c.once()
    assert pc.names() == ["03", "04"] and len(pc.said) == 2


@pytest.mark.parametrize("keep,left", [(1, ["04"]), (3, ["02", "03", "04"]), (0, ["04"]), ("x", ["03", "04"]), (9, ["01", "02", "03", "04"])])
def test_how_many_stay_is_never_less_than_one(pc, keep, left):
    pc.cfg["client"].update(clean_update_backups=True, keep_update_backups=keep)
    pc.c.once()
    assert pc.names() == left


def test_nothing_goes_when_the_newest_copy_is_not_good(tmp_path):
    for n in (1, 2, 3):
        copy(tmp_path, n)
    copy(tmp_path, 4, good=False)
    pc = Pc(tmp_path, on=True)
    rows = pc.c.once()["rows"]
    assert pc.names() == ["01", "02", "03", "04"] and not any(r["go"] for r in rows)
    assert "could not be opened" in next(r["why"] for r in rows if r["name"].startswith("20270304"))


def test_a_damaged_page_is_found(tmp_path):
    for n in (1, 2, 3):
        copy(tmp_path, n)
    f = tmp_path / "update_backups" / "20270303-101112-abc003" / "coordinator.sqlite"
    raw = bytearray(f.read_bytes())
    raw[4096 * 3:4096 * 3 + 600] = b"\xff" * 600
    f.write_bytes(raw)
    os.utime(f, (3000.0, 3000.0))
    pc = Pc(tmp_path, on=True)
    pc.c.once()
    assert pc.names() == ["01", "02", "03"]


def test_changes_beside_the_newest_copy_that_were_never_written_into_it(pc):
    d = pc.state / "update_backups" / "20270304-101112-abc004"
    (d / "coordinator.sqlite-wal").write_bytes(b"w" * 40)
    pc.cfg["client"]["clean_update_backups"] = True
    pc.c.once()
    assert pc.names() == ["01", "02", "03", "04"]


def test_looking_changes_nothing_in_the_copies(pc):
    before = {p: (p.stat().st_mtime_ns, p.stat().st_size) for p in (pc.state / "update_backups").rglob("*") if p.is_file()}
    pc.c.once()
    assert before == {p: (p.stat().st_mtime_ns, p.stat().st_size) for p in (pc.state / "update_backups").rglob("*") if p.is_file()}


def test_what_an_update_did_not_make_stays(pc, tmp_path):
    base = pc.state / "update_backups"
    copy(pc.state, 1, name="before-the-big-change")
    (base / "20270301-101112-abc001" / "notes.txt").write_text("mine")
    (base / "loose.sqlite").write_text("x")
    (base / "20270101-000000-aaaaaa").mkdir()
    (base / "20270101-000000-aaaaaa" / "coordinator.sqlite-wal").write_text("")
    out = tmp_path / "out"
    copy(tmp_path / "far", 1, name="there")
    os.replace(tmp_path / "far" / "update_backups" / "there", out)
    link(base / "20270102-000000-bbbbbb", out)
    pc.cfg["client"]["clean_update_backups"] = True
    rows = {r["name"]: r["why"] for r in pc.c.once()["rows"]}
    assert "20270302-101112-abc002" not in rows                    # the one that went
    assert "did not make it" in rows["before-the-big-change"] and "did not make it" in rows["loose.sqlite"]
    assert "notes.txt" in rows["20270301-101112-abc001"]
    assert "no whole copy" in rows["20270101-000000-aaaaaa"] and "link" in rows["20270102-000000-bbbbbb"]
    assert (out / "coordinator.sqlite").exists() and (base / "20270301-101112-abc001" / "coordinator.sqlite").exists()


def test_a_folder_that_is_a_link_itself(tmp_path):
    for n in (1, 2, 3):
        copy(tmp_path / "far", n)
    (tmp_path / "state").mkdir()
    link(tmp_path / "state" / "update_backups", tmp_path / "far" / "update_backups")
    pc = Pc(tmp_path / "state", on=True)
    assert [r["go"] for r in pc.c.once()["rows"]] == [False]
    assert len(list((tmp_path / "far" / "update_backups").iterdir())) == 3


def test_never_while_an_update_runs(pc):
    pc.cfg["client"]["clean_update_backups"] = True
    pc.t += 10_000
    pc.busy = True
    assert pc.c.maybe_start() is False and pc.c.last == {}
    pc.c.once()                                                    # and one that began during the look
    assert pc.names() == ["01", "02", "03", "04"]
    pc.busy = False
    assert pc.c.maybe_start() is True
    pc.c.thread.join(30)
    assert pc.names() == ["03", "04"]


def test_switched_off_between_the_look_and_the_removal(pc, monkeypatch):
    pc.cfg["client"]["clean_update_backups"] = True
    real = pc.c.look

    def look():
        got = real()
        pc.cfg["client"]["clean_update_backups"] = False
        return got
    monkeypatch.setattr(pc.c, "look", look)
    pc.c.once()
    assert pc.names() == ["01", "02", "03", "04"]


def test_one_that_cannot_be_removed_is_said(pc, monkeypatch):
    pc.cfg["client"]["clean_update_backups"] = True

    def held(*a, **k):
        raise PermissionError(13, "in use")
    monkeypatch.setattr(cleanup.os, "unlink", held)
    rows = pc.c.once()["rows"]
    assert pc.names() == ["01", "02", "03", "04"] and pc.c.cleaned == {}
    assert sum("was not removed" in t for t in pc.said) == 2 and sum("could not be removed" in r["why"] for r in rows) == 2


def test_the_copy_of_an_update_that_could_not_be_put_back(pc):
    pc.cfg["client"]["clean_update_backups"] = True
    pc.broken = None                                               # the notes cannot be read
    assert "none goes" in str(pc.c.once()["rows"]) and pc.names() == ["01", "02", "03", "04"]
    pc.broken = {"20270301-101112-abc001"}
    rows = pc.c.once()["rows"]
    assert pc.names() == ["01", "03", "04"] and "only copy from before" in rows[-1]["why"]


def test_a_folder_that_could_not_go_with_its_copy(pc, monkeypatch):
    pc.cfg["client"]["clean_update_backups"] = True
    with monkeypatch.context() as m:
        def held(*a, **k):
            raise PermissionError(13, "in use")
        m.setattr(cleanup.os, "rmdir", held)
        pc.c.once()
    assert pc.c.cleaned["n"] == 2 and pc.c.cleaned["bytes"] > 100_000 and pc.names() == ["01", "02", "03", "04"]
    pc.c.once()
    assert pc.names() == ["03", "04"]


def test_when_it_looks(pc):
    assert pc.c.maybe_start() is False                             # not right after a start
    pc.t += cleanup.FIRST_S
    assert pc.c.maybe_start() is True
    pc.c.thread.join(30)
    pc.t += 3600
    assert pc.c.maybe_start() is False                             # once a day
    pc.cfg["client"]["keep_update_backups"] = 3
    assert pc.c.maybe_start() is True                              # and soon after a change
    pc.c.thread.join(30)
    assert pc.c.last["keep"] == 3
    pc.t += cleanup.DAY + 1
    assert pc.c.maybe_start() is True
    pc.c.thread.join(30)


def test_no_folder_yet(tmp_path):
    pc = Pc(tmp_path, on=True)
    assert pc.c.beat() == [] and pc.c.once()["rows"] == [] and pc.c.beat()[0]["rows"] == []


def test_an_update_is_busy_from_its_start_to_its_end_also_when_its_notes_are_broken(tmp_path):
    u = selfupdate.Updater.__new__(selfupdate.Updater)
    u.lock, u.thread = threading.RLock(), None
    u.path = lambda: str(tmp_path / "client-update.json")
    assert u.busy() is False
    (tmp_path / "client-update.json").write_text(json.dumps({"job": None, "history": []}))
    assert u.busy() is False and u.not_put_back() == set()
    (tmp_path / "client-update.json").write_text(json.dumps({"job": None, "history": [
        {"id": "a", "status": "failed"}, {"id": "b", "status": "rolled_back"}, {"id": "c", "status": "done"}]}))
    assert u.busy() is False and u.not_put_back() == {"a"}
    (tmp_path / "client-update.json").write_text(json.dumps({"job": {"id": "x", "phase": "restarting_client"}}))
    assert u.busy() is True
    (tmp_path / "client-update.json").write_text('{"job": {"id"')
    assert u.busy() is True and u.not_put_back() is None


def test_the_settings_are_checked_and_on_the_page():
    c = json.loads(json.dumps(config.DEFAULTS))
    was = config.validate(c)
    c["client"].update(clean_update_backups="yes", keep_update_backups=0)
    errs = " ".join(config.validate(c))
    assert "client.clean_update_backups must be true or false" in errs and "client.keep_update_backups" in errs
    assert "clean_update_backups" not in " ".join(was)
    page = open(os.path.join(os.path.dirname(config.__file__), "static", "client.html"), encoding="utf-8").read()
    assert '["client.clean_update_backups"' in page and '["client.keep_update_backups"' in page


def test_the_heartbeat_carries_the_list_and_never_fails_for_it():
    r = relay.Relay.__new__(relay.Relay)
    r.log = lambda t: None
    r.mgr = SimpleNamespace(cleanup=SimpleNamespace(beat=lambda: [{"what": "update_backups"}]))
    assert r._cleanup() == {"cleanup": [{"what": "update_backups"}]}
    r.mgr = SimpleNamespace(cleanup=SimpleNamespace(beat=lambda: 1 / 0))
    assert r._cleanup() == {}
    r.mgr = SimpleNamespace()
    assert r._cleanup() == {}
