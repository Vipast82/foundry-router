"""v0.181.313: the Linux no-Studio rules (Roblox game factory plan 9.2 item 6). A Linux
coordinator with no [studio] main_slot holds every main sprint ("needs a Studio"); a main Studio
that is a slot holds workstation-only sprints ("needs a Windows Studio"); a track, a non-Roblox
project and AU's Windows workstation with its own Studio are never held; the owner's Studio
reservation holds nothing on a Linux coordinator whose main Studio is a slot."""

import inspect
from types import SimpleNamespace

import pytest

from foundry_coordinator import engine as E
from foundry_coordinator import studio_host as SH
from foundry_coordinator import studio_reserve as SR
from foundry_coordinator.projects.roblox.adapter import RobloxGameAdapter
from foundry_coordinator.store import Store


class Tracks:
    def __init__(self, track=False):
        self.track = track

    def is_track(self, P):
        return self.track

    def main_of(self, P):
        return P


@pytest.fixture()
def c(tmp_path):
    store = Store(str(tmp_path / "c.sqlite"))
    store.approve("crash", "VFX-1", [], "test")
    store.approve("crash", "GP-1", [], "test")
    return SimpleNamespace(store=store, tracks=Tracks(), clock=lambda: 1000.0)


def _P(main_slot="", only=(), roblox=True, enabled=True):
    raw = {"studio": {"main_slot": main_slot} if main_slot else {},
           "automation": {"workstation_only_sprints": list(only)},
           "slots": {main_slot: {"container": "studio-slot", "host": "studio@10.0.0.9",
                                 "enabled": enabled}} if main_slot else {}}
    ad = RobloxGameAdapter.__new__(RobloxGameAdapter) if roblox else object()
    return SimpleNamespace(id="crash", profile=SimpleNamespace(raw=raw), adapter=ad)


def _task(c, tid):
    return c.store.task("crash", tid)


def _notices(c):
    return [e for e in c.store.events("crash") if e["kind"] == "operator_notice"]


def test_windows_with_its_own_studio_holds_nothing(c):
    P = _P(only=("VFX-*",))
    assert SH.hold(c, P, _task(c, "VFX-1"), windows=True) == ""
    assert SH.hold(c, P, _task(c, "GP-1"), windows=True) == ""
    assert _notices(c) == []


def test_linux_without_a_main_slot_holds_every_main_sprint_once(c):
    P = _P()
    why = SH.hold(c, P, _task(c, "GP-1"), windows=False)
    assert why.startswith("needs a Studio:") and "[studio] main_slot" in why
    assert _task(c, "GP-1")["data"][SH.KEY] == why
    assert SH.hold(c, P, _task(c, "GP-1"), windows=False) == why
    assert SH.hold(c, P, _task(c, "VFX-1"), windows=False) == why   # another sprint: same reason
    n = _notices(c)
    assert len(n) == 1                              # one Inbox item per project, not per sprint
    assert n[0]["detail"]["alert_class"] == "watch" and n[0]["detail"]["title"] == "crash needs a Studio"
    assert SH.held(_task(c, "GP-1")) and SH.held(_task(c, "VFX-1"))
    # a slot assigned and named: the hold lifts and its record goes
    P2 = _P(main_slot="ws-studio")
    assert SH.hold(c, P2, _task(c, "GP-1"), windows=False) == ""
    assert SH.KEY not in _task(c, "GP-1")["data"]


def test_a_slot_main_studio_holds_workstation_only_sprints(c):
    P = _P(main_slot="slot-2", only=("VFX-*",))
    for win in (True, False):
        why = SH.reason(c, P, "VFX-1", windows=win)
        assert why.startswith("needs a Windows Studio:") and "slot-2" in why
        assert SH.reason(c, P, "GP-1", windows=win) == ""
    SH.hold(c, P, _task(c, "VFX-1"), windows=False)
    assert _notices(c)[0]["detail"]["title"] == "VFX-1 needs a Windows Studio"


def test_a_main_slot_that_is_not_enabled_holds_on_linux_only(c):
    P = _P(main_slot="ws-studio", enabled=False)
    why = SH.reason(c, P, "GP-1", windows=False)
    assert why.startswith("needs a Studio:") and "ws-studio" in why and "not enabled" in why
    assert SH.reason(c, P, "GP-1", windows=True) == ""          # Windows: its own Studio, as before
    P = _P(main_slot="ws-studio", enabled=False, only=("VFX-*",))
    assert SH.reason(c, P, "VFX-1", windows=True) == ""         # ... workstation-only sprints too


def test_tracks_and_other_projects_are_never_held(c):
    assert SH.reason(c, _P(roblox=False), "GP-1", windows=False) == ""
    c.tracks.track = True
    assert SH.reason(c, _P(), "GP-1", windows=False) == ""
    assert SH.reason(c, _P(main_slot="s", only=("VFX-*",)), "VFX-1", windows=False) == ""


def test_the_engine_holds_before_any_lock_or_agent():
    src = inspect.getsource(E.Coordinator)
    i = src.index("why = studio_host.hold(self, P, t)")
    assert i < src.index("agent_lease.ask(self, P, tid, f\"a{attempt}\"")
    assert "self.store.release(P.id, t[\"task_id\"], give)" in src[i:i + 500]
    assert "return self._note(P, t, why)" in src[i:i + 600]
    lane = inspect.getsource(E.Coordinator._main_sprint_in_flight)
    assert "if studio_host.held(o):" in lane
    # a held sprint gives its place: it rejoins behind the sprint that took the checkout
    yields = inspect.getsource(E.Coordinator._mark_lane_yields)
    assert "out = studio_host.held(o)" in yields and "if not out and (o[\"state\"] in self.MAIN_IN_FLIGHT" in yields


def test_the_owner_reservation_holds_nothing_on_a_linux_coordinator_with_a_slot(c, monkeypatch):
    c.store.set_meta(SR.KEY.format(pid="crash"),
                     __import__("json").dumps({"by": "victor", "reason": "playtest",
                                               "since": 900.0, "until": 5000.0}))
    monkeypatch.setattr(SH, "windows_here", lambda: True)
    assert SR.blocks(c, _P(main_slot="slot-2"))                 # Windows: as before
    monkeypatch.setattr(SH, "windows_here", lambda: False)
    assert SR.blocks(c, _P(main_slot="slot-2")) == ""
    assert SR.blocks(c, _P())                                   # Linux without a slot: as before


def test_a_held_sprint_leaves_the_lane_and_rejoins_behind(tmp_path):
    """A started main sprint held for a Studio does not keep the next one out, and once its
    hold lifts it comes back behind the sprint that took the checkout (no turn-taking)."""
    from foundry_coordinator import states as S
    from tests.coordinator.helpers import coordinator, make_repo, write_ok, write_profile
    from tests.coordinator.test_engine import T1, T2
    root, _ = make_repo(tmp_path, "game", [T1, T2])
    prof = write_profile(tmp_path, "game", root)
    c = coordinator(tmp_path, [prof], {"game": write_ok("src/b.txt")})
    P = c.projects["game"]
    for tid in ("T1", "T2"):
        c.approve("game", tid, [], "victor")
    c.clock = lambda: 500.0
    c.store.update_task("game", "T1", state=S.CHANGES_REQUIRED, started_ts=100.0,
                        data={SH.KEY: "needs a Windows Studio: T1 ..."})
    c.store.update_task("game", "T2", state=S.READY, started_ts=490.0)
    assert c._main_sprint_in_flight(P, c.store.task("game", "T2")) == ""   # held: out of the lane
    c._mark_lane_yields(P, c.store.task("game", "T2"))                     # T2 takes the checkout
    c.store.merge_data("game", "T1", **{SH.KEY: None})                     # the hold lifts
    assert c._main_sprint_in_flight(P, c.store.task("game", "T2")) == ""   # T2 keeps it
    assert c._main_sprint_in_flight(P, c.store.task("game", "T1")) == "T2"
