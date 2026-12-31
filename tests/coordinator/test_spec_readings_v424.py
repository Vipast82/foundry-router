"""Spec readings measure themselves again and say how old they are; the last good reading of a slot stays."""
import json
import threading
import time
from types import SimpleNamespace as NS

import pytest

from foundry_client import relay as R
from foundry_client import specs as CS
from foundry_coordinator import slotkeep as SK
from foundry_router import fleet as FL
from foundry_router import machine_specs as MS

ROW = {"label": "Disk size", "have": "160 GB", "level": "ok", "text": ""}


def spec(ts, level="ok", **more):
    return {"level": level, "rows": [ROW], "ts": ts, **more}


# ------------------------------------------------------------------ the slots
def test_a_failed_check_keeps_the_newer_reading_and_says_so():
    st = {}
    SK._specs_seen(st, spec(100.0), 100.0)
    assert st["specs"] == spec(100.0)
    SK._specs_seen(st, {**spec(50.0, "red"), "failed": "timed out"}, 200.0)      # an older file in its place
    assert st["specs"] == {**spec(100.0), "failed": "timed out", "failed_at": 200.0}
    SK._specs_seen(st, {}, 300.0)
    assert st["specs"]["ts"] == 100.0 and st["specs"]["failed"] == "no answer"
    SK._specs_seen(st, spec(400.0, "red"), 400.0)
    assert st["specs"] == spec(400.0, "red")
    new = {}
    SK._specs_seen(new, {}, 1.0)
    assert new == {}
    SK._specs_seen(new, {**spec(50.0), "failed": "timed out"}, 2.0)              # better than nothing
    assert new["specs"]["ts"] == 50.0 and new["specs"]["failed"]


def test_a_slot_that_does_not_answer_keeps_its_last_reading():
    st, disk = {}, {"pct": 0, "free_gb": 90, "total_gb": 160}
    fnd = {"version": "1.2.3", "head": "abc", "image": "1.2.2", "started": "a"}
    SK._keep_reading(st, disk, fnd, 100.0)
    st["specs_at"] = 100.0
    assert (st["disk"], st["foundry"], st["read_ts"]) == (disk, fnd, 100.0) and "lost" not in st
    for now in (700.0, 1300.0):
        SK._keep_reading(st, {"error": "no route"}, {"error": "no route"}, now)
        assert (st["disk"], st["foundry"], st["read_ts"]) == (disk, fnd, 100.0)
        assert st["lost"] == {"ts": 700.0, "why": "no route", "what": "", "read": 100.0}
    SK._keep_reading(st, {}, {}, 1400.0, "OSError: the lease")                    # the round broke off before it
    assert st["lost"]["why"] == "OSError: the lease"
    SK._keep_reading(st, disk, {"version": "1.2.4", "head": "def"}, 1900.0)       # the container is not up yet
    assert st["foundry"]["version"] == "1.2.4" and st["foundry"]["image"] == "1.2.2" and st["read_ts"] == 1900.0
    assert (st["lost"]["what"], st["lost"]["read"]) == ("image", 100.0) and "specs_at" not in st
    SK._keep_reading(st, disk, {"error": "no version found"}, 2000.0)
    assert (st["lost"]["what"], st["lost"]["read"]) == ("Foundry and image", 100.0)
    assert st["foundry"]["version"] == "1.2.4" and "error" not in st["foundry"]
    SK._keep_reading(st, disk, fnd, 2500.0)
    assert "lost" not in st and st["foundry"] == fnd                              # all read again
    never = {}
    SK._keep_reading(never, {"error": "x"}, {"error": "x"}, 5.0)
    assert never["disk"] == {"error": "x"} and never["read_ts"] is None and "lost" not in never


@pytest.mark.parametrize("idle", [True, False], ids=["idle", "a gate runs"])
def test_a_linux_slot_is_measured_in_every_round_unless_it_is_away(monkeypatch, idle):
    from tests.coordinator import test_windows_w4_v349 as W
    c, P = W._world({"slot-2": {k: v for k, v in W.REMOTE.items() if k != "id"}})
    seen, df = [], "Filesystem 1024-blocks Used Available Capacity Mounted on\n/dev/x 167772160 67108864 100663296 40% /\n"
    away = [False]

    def run(argv, timeout=60, stdout=None, stdin=None):
        text = str(argv[-1])
        seen.append((text, timeout))
        if away[0]:
            return 255, "no route to host"
        return (0, json.dumps(spec(time.time()))) if "spec-check" in text else (0, df) if "df -P" in text else (0, "")
    monkeypatch.setattr(SK, "_run", run)
    W._quiet(monkeypatch, idle)

    def rounds():
        seen.clear()
        for st in (c.__dict__.get("_slotkeep") or {}).get(P.id, {}).values():
            st["at"] = -1e18
        W._round(c, P)
        return [t for x, t in seen if "spec-check" in x]
    assert rounds() == [SK.SPEC_LINUX_TIMEOUT_S] and rounds() == [SK.SPEC_LINUX_TIMEOUT_S]
    row = SK.view(c, P)["slot-2"]
    assert row["specs"]["level"] == "ok" and row["disk_pct"] == 40 and "lost" not in row
    away[0] = True
    assert rounds() == []
    row = SK.view(c, P)["slot-2"]
    assert row["disk_pct"] == 40 and row["lost"]["why"] and "does not answer, last read 0 min ago" in SK.words(row)
    # and the coordinator's report to the router carries it
    from foundry_coordinator import control as C
    me = NS(c=c, store=c.store, clock=c.clock)
    tm = NS(status=lambda P: {"tracks": []}, main_of=lambda P: P, is_track=lambda P: False)
    assert C.ControlChannel._track_status_of(me, tm, P)["slots"]["slot-2"]["lost"]["why"] == row["lost"]["why"]


# ------------------------------------------------------------------ this machine
def facts(**more):
    return {"cores": 8, "ram_gb": 32.0, "disk_free_gb": 300.0, "disk_path": "x", "gpus": [], "os": {"supported": True},
            "router": "", "rtt_ms": None, "link_mbps": None, "unread": [], **more}


def test_a_disk_that_cannot_be_read_keeps_the_last_result(tmp_path):
    good = CS.recheck({}, "", tmp_path, facts())
    row = next(r for r in good["rows"] if r["id"] == "disk")
    assert row["level"] == "ok"
    bad = CS.recheck({}, "", tmp_path, facts(disk_free_gb=0.0, unread=["disk"]))
    assert bad["rows"] == good["rows"] and bad["ts"] == good["ts"] and bad["failed"] == "the disk could not be read"
    told = MS.summary(CS.report(CS.load(tmp_path)))
    assert told["failed"] == bad["failed"] and told["failed_at"] >= good["ts"] and told["ts"] == good["ts"]
    assert "failed" not in MS.summary(CS.report(CS.recheck({}, "", tmp_path, facts())))


def test_measure_says_what_it_could_not_read(monkeypatch):
    def gone(p):
        raise OSError("gone")
    monkeypatch.setattr(CS, "win_facts", lambda *a: {})
    monkeypatch.setattr(CS, "gpus", lambda **k: [])
    monkeypatch.setattr(CS.shutil, "disk_usage", gone)
    assert CS.measure("x")["unread"] == ["disk"]
    monkeypatch.setattr(CS.shutil, "disk_usage", lambda p: NS(free=0))
    full = CS.measure("x")
    assert full["unread"] == [] and full["disk_free_gb"] == 0.0                   # a full disk was read


def test_the_client_measures_after_its_start_and_once_a_day():
    now, ran, stop = [1000.0], [], threading.Event()
    relay = R.Relay(NS(cfg=None), {"client": {"backend_url": "http://x"}}, "k", clock=lambda: now[0], log=lambda t: None)

    class Stop:
        def is_set(self):
            return stop.is_set()

        def wait(self, s):
            now[0] += 3600 if ran else 60
            if len(ran) >= 3:
                stop.set()

    def measure():
        ran.append(now[0])
        raise RuntimeError("a bad day")                    # the next day all the same
    relay.measure_specs = measure
    relay.keep_specs(Stop())
    assert 120 <= ran[0] - 1000 <= 180 and all(86400 <= b - a <= 90000 for a, b in zip(ran, ran[1:]))


def test_a_router_that_does_not_answer_leaves_the_saved_minimums(monkeypatch):
    got = []
    monkeypatch.setattr(CS, "recheck", lambda th, url, root="": got.append((th, url, root)) or {})
    relay = R.Relay(NS(cfg={"client": {"backend_url": "http://x"}, "workspace": {"deploy": "/a/deploy"}}),
                    {"client": {"backend_url": "http://x"}}, "k")
    relay.machine_specs = lambda: 1 / 0
    relay.measure_specs()
    assert got == [({}, "http://x", "/a")]


# ------------------------------------------------------------------ Fleet
def test_the_low_warning_names_the_age():
    now = time.time()
    row = FL._new_row("slot-9", "slot")
    row["specs"] = spec(now - 49 * 86400, "red")
    text = [w["text"] for w in FL._warnings([row], [], "1.0.0", now) if w["kind"] == "slot_specs_red"]
    assert text and "(measured 49 days ago)" in text[0]


@pytest.mark.parametrize("what,left", [(None, {"disk_full", "version_mismatch"}), ("", set()), ("Foundry", {"disk_full"}),
                                       ("image", {"disk_full", "version_mismatch"})])
def test_a_kept_reading_warns_of_nothing(what, left):
    row = FL._new_row("slot-9", "slot")
    row.update(disk_pct=97, version="0.0.1", version_ok=False)
    if what is not None:
        row["lost"] = {"read": 1.0, "why": "x", "what": what}
    assert {w["kind"] for w in FL._warnings([row], [], "1.0.0", time.time())} & {"disk_full", "version_mismatch"} == left
