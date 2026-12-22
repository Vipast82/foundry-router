"""v0.181.307: the coordinator's side of the slot pool (slot_pool.py; plan 8.2): slot_release
refuses while the slot is busy, unbinds idle tracks, records the release (track_set_slot then
refuses the slot), and slot_assigned clears it. The heartbeat declares `slot_pool`."""

import json
from types import SimpleNamespace

import pytest

from foundry_coordinator import slot_pool as SP


class Store:
    def __init__(self):
        self._locks, self._meta, self._tracks, self._tasks, self.events = [], {}, [], {}, []

    def locks(self):
        return list(self._locks)

    def meta(self, k):
        return self._meta.get(k)

    def set_meta(self, k, v):
        self._meta[k] = v

    def tracks(self, pid=None):
        return list(self._tracks)

    def task(self, pid, tid):
        return self._tasks.get(tid)

    def event(self, pid, tid, kind, detail=None):
        self.events.append((kind, detail))


class Tracks:
    def __init__(self, store):
        self.store, self.calls = store, []

    def main_of(self, P):
        return P

    def set_slot(self, P, name, slot, actor):
        self.calls.append((name, slot))
        for r in self.store._tracks:
            if r["name"] == name:
                r["data"] = {k: v for k, v in r["data"].items() if k != "slot"}


def _c(main_slot=""):
    raw = {"slots": {"slot-2": {"container": "studio-slot"}}}
    if main_slot:
        raw["studio"] = {"main_slot": main_slot}
    P = SimpleNamespace(id="animaluprising", profile=SimpleNamespace(id="animaluprising", raw=raw))
    store = Store()
    c = SimpleNamespace(store=store, studio_calls=None, projects={"animaluprising": P})
    c.tracks = Tracks(store)
    return c, P


def test_release_unbinds_idle_tracks_and_records_it():
    c, P = _c()
    c.store._tracks = [{"name": "t1", "sprints": ["S1"], "data": {"slot": "slot-2"}},
                       {"name": "t2", "sprints": [], "data": {"slot": "slot-1"}}]
    c.store._tasks = {"S1": {"state": "COMPLETE"}}
    r = SP.release(c, P, "slot-2", "victor", to_project="crashmageddon")
    assert r["ok"] and r["unbound"] == ["t1"] and not r["already"]
    assert c.tracks.calls == [("t1", "none")]
    rel = SP.released(c.store, "animaluprising", "slot-2")
    assert rel["to"] == "crashmageddon" and rel["unbound"] == ["t1"]
    assert c.store.events[-1][0] == "slot_released"
    SP.assigned(c, P, "slot-2", "victor", from_project="crashmageddon")
    assert SP.released(c.store, "animaluprising", "slot-2") is None


@pytest.mark.parametrize("setup, why", [
    (lambda c: c.store._locks.append({"resource": "slot:slot-2", "project_id": "animaluprising",
                                      "task_id": "S9"}), "holds slot:slot-2"),
    (lambda c: (c.store._tracks.append({"name": "t1", "sprints": ["S1"], "data": {"slot": "slot-2"}}),
                c.store._tasks.update({"S1": {"state": "IMPLEMENTING"}})), "unfinished work"),
])
def test_release_refuses_a_busy_slot(setup, why):
    c, P = _c()
    setup(c)
    with pytest.raises(SP.SlotPoolError, match=why):
        SP.release(c, P, "slot-2", "victor")
    assert SP.released(c.store, "animaluprising", "slot-2") is None


def test_release_refuses_the_main_slot_and_a_running_gate():
    c, P = _c(main_slot="slot-2")
    with pytest.raises(SP.SlotPoolError, match="main_slot"):
        SP.release(c, P, "slot-2", "victor")
    c, P = _c()
    c.store._tracks = [{"name": "t1", "sprints": ["S1"], "data": {"slot": "slot-2"}}]
    c.store._tasks = {"S1": {"state": "COMPLETE"}}
    c.studio_calls = SimpleNamespace(active=lambda P, tid: tid == "S1")
    with pytest.raises(SP.SlotPoolError, match="Studio gate"):
        SP.release(c, P, "slot-2", "victor")


def test_a_slot_the_project_does_not_have_is_already_released():
    c, P = _c()
    r = SP.release(c, P, "slot-7", "victor")
    assert r["ok"] and r["already"]


def test_the_control_handler_reports_applied_and_rejected():
    from foundry_coordinator import control as C
    c, P = _c()
    reports = []
    bridge = C.ControlChannel.__new__(C.ControlChannel)
    bridge.c = c
    bridge._report = lambda a, status, detail, result=None: reports.append((status, detail, result))
    bridge._slot_action({"kind": "slot_release", "project_id": "animaluprising",
                         "payload": {"slot": "slot-2", "to": "crashmageddon"}}, "victor")
    assert reports[-1][0] == "applied" and reports[-1][2]["slot"] == "slot-2"
    c.store._locks.append({"resource": "slot:slot-2", "project_id": "x", "task_id": "S1"})
    SP.forget(c.store, "animaluprising", "slot-2")
    bridge._slot_action({"kind": "slot_release", "project_id": "animaluprising",
                         "payload": {"slot": "slot-2"}}, "victor")
    # v0.181.336: a lock clears by itself: the release is queued, tried again on each poll
    assert reports[-1][0] == "queued" and "holds slot:slot-2" in reports[-1][1]
    bridge._slot_action({"kind": "slot_assigned", "project_id": "animaluprising",
                         "payload": {"slot": "slot-2", "from": "x"}}, "victor")
    assert reports[-1][0] == "applied"


def test_the_heartbeat_declares_slot_pool_and_its_kinds():
    import inspect
    from foundry_coordinator import control as C
    src = inspect.getsource(C.ControlChannel._beat)
    assert "SP.FEATURE" in src and "*SP.KINDS" in src
    assert SP.FEATURE == "slot_pool" and SP.KINDS == ("slot_release", "slot_assigned", "slot_ask")


def test_track_set_slot_refuses_a_released_slot(tmp_path):
    from foundry_coordinator.tracks import manager as M
    src = open(M.__file__, encoding="utf-8").read()
    assert src.count("SP.blocked(self.store, P.id, slot, P.profile)") == 2   # create, set_slot
    store = Store()
    store.set_meta("slot_released:animaluprising:slot-2", json.dumps({"released": True,
                                                                     "to": "crashmageddon"}))
    assert SP.released(store, "animaluprising", "slot-2")["to"] == "crashmageddon"
    assert "released for crashmageddon" in SP.blocked(store, "animaluprising", "slot-2")


def test_auto_fill_skips_a_released_slot():
    from foundry_coordinator import slotfill
    c, P = _c()
    assert slotfill.free_slots(c, P) == ["slot-2"]
    SP.release(c, P, "slot-2", "victor", to_project="crashmageddon")
    assert slotfill.free_slots(c, P) == []
    SP.assigned(c, P, "slot-2", "victor")
    assert slotfill.free_slots(c, P) == ["slot-2"]


def test_a_failed_unbind_binds_the_others_again():
    c, P = _c()
    c.store._tracks = [{"name": "t1", "sprints": [], "data": {"slot": "slot-2"}},
                       {"name": "t2", "sprints": [], "data": {"slot": "slot-2"}}]
    calls = c.tracks.calls

    def set_slot(P, name, slot, actor):
        calls.append((name, slot))
        if name == "t2" and slot == "none":
            raise RuntimeError("lock taken")
    c.tracks.set_slot = set_slot
    with pytest.raises(SP.SlotPoolError, match="could not unbind"):
        SP.release(c, P, "slot-2", "victor")
    assert calls == [("t1", "none"), ("t2", "none"), ("t1", "slot-2"), ("t2", "slot-2")]
    assert SP.released(c.store, "animaluprising", "slot-2") is None
