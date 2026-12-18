"""v0.181.352 (D64, the coordinator's part): a Windows slot's `foundry-slot status` prints
"relay-tools: ..." (the Studio MCP calls its relay refused since the Studio account's client
started, from the relay's ping). The upkeep reads it through its existing status call; the board
and the Lead's view, the heartbeat and Fleet show it; an event comes when the count grows, and
when the relay lets every tool through (a Studio client older than v0.181.352), with a Fleet
warning. Every command is captured (SK._run): nothing runs on a slot."""
import pytest

from foundry_coordinator import slotkeep as SK
from foundry_coordinator import slots as SL
from tests.coordinator.test_windows_hardening_v351 import _status
from tests.coordinator.test_windows_w4_v349 import _quiet, _round, _runner, _world
from tests.coordinator.test_windows_reseed_w3a_v346 import WIN


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setattr(SL, "_LANES_CHECKS", {})
    monkeypatch.setattr(SL, "_STATUS_FAILS", {})
    monkeypatch.setattr(SL, "_LANES_STORE", [None])


def _with(line):
    return _status().replace("\nidle\n", f"\n{line}\nidle\n")


def test_status_gives_the_relay_tools_line_before_the_idle_or_busy_line():
    rt = lambda line: SK.parse_status(_with(line)).get("relay_tools")  # noqa: E731
    assert rt("relay-tools: limited, 0 refused") == {"limited": True, "refused": 0, "names": []}
    assert rt("relay-tools: limited, 3 refused (last: upload_asset, method:resources/read, "
              "batch)") == {"limited": True, "refused": 3,
                              "names": ["upload_asset", "method:resources/read", "batch"]}
    # check of the fixes: a made-up name cannot hide the count; a long count is still read
    assert rt("relay-tools: limited, 1 refused (last: x))") == {"limited": True, "refused": 1,
                                                                 "names": []}
    assert rt("relay-tools: limited, 12345678901 refused")["refused"] == 12345678901
    assert rt("relay-tools: not limited (client older than v0.181.352)") == {"limited": False}
    assert rt("relay-tools: not read") is None
    assert rt("relay-tools: limited, lots refused") is None
    # names that are not names are left out; nothing from the busy/idle line on
    assert rt("relay-tools: limited, 1 refused (last: a b)")["names"] == []
    busy = _status().replace("\nidle\n", "\nbusy: x relay-tools: limited, 9 refused\n")
    assert "relay_tools" not in SK.parse_status(busy)
    # the other keys as before
    assert SK.parse_status(_with("relay-tools: limited, 0 refused"))["scripts"] == "0.181.351"


def test_the_words():
    assert SK.relay_words(None) == "" and SK.relay_words({"limited": True, "refused": 0}) == ""
    assert SK.relay_words({"limited": True, "refused": 2, "names": ["upload_asset"]}) == (
        "2 Studio MCP call(s) or message(s) refused by the relay since the Studio client started "
        "(D64; last: upload_asset)")
    assert SK.relay_words({"limited": False}).startswith(
        "its Studio MCP relay lets every tool through (the Studio account's client is older "
        "than v0.181.352): run install\\slot.ps1 -Repair")


def test_the_upkeep_reads_it_and_the_board_the_heartbeat_and_events_carry_it(monkeypatch):
    c, P = _world({"slot-w": dict(WIN)})
    line = ["relay-tools: limited, 0 refused"]
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot status", (0, _with(line[0])))], []))
    _quiet(monkeypatch)
    _round(c, P)
    v = SK.view(c, P)["slot-w"]
    assert "relay_tools" not in v                        # nothing refused: nothing said
    assert not [k for k, d in c.store.events if k.startswith("slot_relay")]
    c.now = 1000.0 + SK.CHECK_EVERY_S + 1                # the next round reads it again
    line[0] = "relay-tools: limited, 2 refused (last: upload_asset, export_rbxm)"
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot status", (0, _with(line[0])))], []))
    _round(c, P)
    v = SK.view(c, P)["slot-w"]
    want = ("2 Studio MCP call(s) or message(s) refused by the relay since the Studio client "
            "started (D64; "
            "last: upload_asset, export_rbxm)")
    assert v["relay_tools"] == want and want in SK.words(v)
    ev = [d for k, d in c.store.events if k == "slot_relay_refused"]
    assert ev == [{"slot": "slot-w", "refused": 2, "names": ["upload_asset", "export_rbxm"]}]
    # the same count again: no second event
    c.now += SK.CHECK_EVERY_S + 1
    _round(c, P)
    assert len([k for k, d in c.store.events if k == "slot_relay_refused"]) == 1
    # check of the fixes: a read without the relay line (Studio client down) keeps the last
    # reading, and the next read with the same count sends no second event
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot status", (0, _with(
        "relay-tools: not read")))], []))
    c.now += SK.CHECK_EVERY_S + 1
    _round(c, P)
    assert SK.view(c, P)["slot-w"]["relay_tools"] == want
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot status", (0, _with(line[0])))], []))
    c.now += SK.CHECK_EVERY_S + 1
    _round(c, P)
    assert len([k for k, d in c.store.events if k == "slot_relay_refused"]) == 1
    # an older Studio client: the relay lets every tool through
    c.now += SK.CHECK_EVERY_S + 1
    line[0] = "relay-tools: not limited (client older than v0.181.352)"
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot status", (0, _with(line[0])))], []))
    _round(c, P)
    assert "lets every tool through" in SK.view(c, P)["slot-w"]["relay_tools"]
    assert [d for k, d in c.store.events if k == "slot_relay_unlimited"] == [{"slot": "slot-w"}]


def test_the_heartbeat_carries_it(monkeypatch):
    c, P = _world({"slot-w": dict(WIN)})
    monkeypatch.setattr(SK, "_run", _runner([("foundry-slot status", (0, _with(
        "relay-tools: limited, 1 refused (last: upload_asset)")))], []))
    _quiet(monkeypatch)
    _round(c, P)
    from foundry_coordinator.control import ControlChannel
    me = type("X", (), {"c": c, "store": c.store, "clock": c.clock})()
    tm = type("TM", (), {"status": lambda self, P: {"tracks": []},
                         "main_of": lambda self, P: P})()
    st = ControlChannel._track_status_of(me, tm, P)
    assert st["slots"]["slot-w"]["relay_tools"].startswith("1 Studio MCP call(s) or message(s) refused")


def test_fleet_shows_it_and_warns_only_when_nothing_is_limited(app, client):
    from tests.test_slot_pool_v307 import _slot
    from tests.test_windows_w4_v349 import _beat, _row, _warn, _windows
    svc = _slot(app, client)
    _windows(svc)
    refused = ("2 Studio MCP call(s) or message(s) refused by the relay since the Studio client "
               "started (D64; "
               "last: upload_asset)")
    _beat(svc, "animaluprising", {"slot-2": {"os": "windows", "relay_tools": refused}})
    assert _row(client)["relay_tools"] == refused
    assert not _warn(client, "windows_relay_tools")
    unl = SK.relay_words({"limited": False})
    _beat(svc, "animaluprising", {"slot-2": {"os": "windows", "relay_tools": unl}})
    w = _warn(client, "windows_relay_tools")
    assert len(w) == 1 and w[0]["machine"] == "slot-2" and w[0]["fix"] == unl
