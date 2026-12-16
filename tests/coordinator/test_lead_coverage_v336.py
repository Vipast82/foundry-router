"""v0.181.336 (gap audit release 2, Lead coverage): stops that reached the owner or a paid
Lead case although the coordinator can handle them. The gate's own stops (hand edits,
instances missing from the place, a failed push, a held record, wrong classes), slot stops
(a moved slot, the record copy), a reseed that keeps failing, a refused slot release, refused
hand-backs, a lease the router refuses for good, a disabled persona, a closed backend, a kit
branch that cannot land, and the Studio import nobody ran. Fakes and temp stores only."""

from __future__ import annotations

import json
import os
import subprocess
from types import SimpleNamespace

import pytest

from foundry_coordinator import autoheal as AH
from foundry_coordinator import states as S
from foundry_coordinator.store import Store
from tests.coordinator.test_fast_lane import env  # noqa: F401  (fixture)
from tests.coordinator.test_studio_sync_v299 import game  # noqa: F401  (fixture)

HAND = ("Studio push: 1 script(s) this sprint changes were edited by hand in Studio and left "
        "alone: src/server/Main.server.lua (branch studio-edits/ws-1-abc). The owner accepts, "
        "merges or discards them in the Inbox; the sprint waits")
MISSING = ("2 of 3 instance(s) the tests need are not in the place: Workspace.Map.Arena, "
           "ServerStorage.Enemies. Models live in the place: add them in Studio (and save the "
           "place), then gate again; nothing was tested")
PUSHFAIL = "Studio push failed for 2 of 9 file(s) at HEAD 0123456789ab: a: timeout; b: timeout"
HELD = ("Studio push: the Studio hand-edit record cannot be read ([Errno 13] Permission "
        "denied); nothing was pushed")
CLASS = ("Studio push: 1 instance(s) Foundry did not make have the wrong class for HEAD (left "
         "alone): ServerScriptService.Main (Script, HEAD wants ModuleScript). Run ...")
MOVED = ("scripted Studio gate: SLOT FAIL: this slot serves other-game, not crash: it was moved "
         "to another project (Access → Machines)")
RECORD = ("scripted Studio gate: SLOT FAIL: the Studio hand-edit record could not be copied to "
          "the slot: rc=255")


# ---- the signatures ---------------------------------------------------------------------

@pytest.mark.parametrize("text,sig", [(HAND, "hand_edits"), (MISSING, "place_instances"),
                                      (PUSHFAIL, "studio_push_failed"), (HELD, "record_held"),
                                      (CLASS, "class_conflict"), (MOVED, "slot_moved"),
                                      (RECORD, "slot_record")])
def test_the_gate_and_slot_stops_have_signatures(text, sig):
    assert AH.plan("studio_calls_error", "scripted Studio gate: " + text) == (sig, "restart")
    assert AH.plan("fast_lane_gate_error", "fast lane: " + text) == (sig, "verify")


# ---- a small coordinator ----------------------------------------------------------------

AUTO = {"auto_heal_retries": 2, "infra_backoff_seconds": 60, "infra_wait_notice_minutes": 30}


def _c(tmp_path, monkeypatch, now=1_000_000.0):
    monkeypatch.setattr(AH, "auto_get", lambda P, k: AUTO[k])
    store = Store(str(tmp_path / "c.sqlite"))
    store.approve("crash", "GP-1", [], "test")
    clock = [now]
    c = SimpleNamespace(store=store, clock=lambda: clock[0], log=lambda m: None)
    P = SimpleNamespace(id="crash", ws=SimpleNamespace(head=lambda: "a" * 40),
                        profile=SimpleNamespace(workspace=str(tmp_path / "ws")), adapter=None)
    return c, P, clock


def _run(store, sid, ready=True):
    if ready:
        store.transition("crash", "GP-1", S.READY, {"deps_satisfied": True})
    store.transition("crash", "GP-1", S.IMPLEMENTING, {"session_id": sid, "base_sha": "a" * 40,
                                                       "run_id": "r-" + sid})


class _Proc:
    def __init__(self, pid):
        self.pid = pid

    def poll(self):
        return None

    def wait(self, timeout=None):
        return 0


def _stop(c, P, reason, cls="studio_calls_error"):
    t = c.store.task("crash", "GP-1")
    return AH.try_heal(c, P, t, S.BLOCKED, {"blocker": reason}, cls, {})


def _notices(c, kind=None):
    return [e for e in c.store.events("crash") if e["kind"] == "operator_notice"
            and (kind is None or (e.get("detail") or {}).get("kind") == kind)]


# ---- instances missing from the place: the owner, then the coordinator's own check -------

def test_missing_instances_stop_for_the_owner_without_a_rerun_or_a_lead_case(tmp_path,
                                                                             monkeypatch):
    c, P, clock = _c(tmp_path, monkeypatch)
    monkeypatch.setattr(AH, "_can_check", lambda c, P: False)          # a slot's Studio
    out = _stop(c, P, "scripted Studio gate: " + MISSING)
    t = c.store.task("crash", "GP-1")
    assert out is not None and t["state"] == S.BLOCKED
    assert t["blocker"].startswith("needs the owner (place_instances)")
    assert "auto_heal" not in (t["data"] or {})                         # nothing scheduled
    assert "Retry the sprint on the Queue" in t["blocker"] and "Workspace.Map.Arena" in \
        t["blocker"] and len(t["blocker"]) <= 1000
    assert not _notices(c)                    # the Control Center's BLOCKED alert says it
    assert any(e["kind"] == "owner_stop" for e in c.store.events("crash"))
    assert AH.step(c, P, t) is False                                     # nothing to step


def test_the_place_is_checked_again_and_the_sprint_restarts_when_it_has_them(tmp_path,
                                                                             monkeypatch):
    c, P, clock = _c(tmp_path, monkeypatch)
    monkeypatch.setattr(AH, "_can_check", lambda c, P: True)
    from foundry_coordinator import fast_lane, studio_calls
    monkeypatch.setattr(fast_lane, "settings", lambda P: {"gate_module": "gm.studio_gate"})
    monkeypatch.setattr(studio_calls, "game_flags", lambda P: ["--game-id", "crash"])
    started = []

    class Proc:
        pid = 4242

    def popen(argv, **kw):
        started.append(argv)
        return Proc()
    monkeypatch.setattr(AH.subprocess, "Popen", popen)
    monkeypatch.setattr(AH, "pid_alive", lambda pid: False)
    _stop(c, P, "scripted Studio gate: " + MISSING)
    t = c.store.task("crash", "GP-1")
    ah = t["data"]["auto_heal"]
    assert ah["owner"] and ah["retry_at"] == clock[0] + AH.OWNER_RECHECK_S
    assert "checked every 15 min" in t["blocker"]
    assert AH.step(c, P, t) is True and not started                      # not yet due
    clock[0] += AH.OWNER_RECHECK_S
    assert AH.step(c, P, c.store.task("crash", "GP-1")) is True
    [argv] = started
    assert argv[-1] == "place-check" and "--game-id" in argv and "gm.studio_gate" in argv
    log = AH._check_log(P, "GP-1")
    with open(log, "w", encoding="utf-8") as f:
        f.write("PLACE CHECK MISSING: 1 of 3 instance(s) the tests need are not in ...\n")
    assert AH.step(c, P, c.store.task("crash", "GP-1")) is True          # read: still missing
    t = c.store.task("crash", "GP-1")
    assert t["state"] == S.BLOCKED and "MISSING" in t["data"]["auto_heal"]["last_check"]
    clock[0] += AH.OWNER_RECHECK_S
    AH.step(c, P, t)                                                     # a second check starts
    with open(log, "w", encoding="utf-8") as f:
        f.write("PLACE CHECK OK\n")
    assert AH.step(c, P, c.store.task("crash", "GP-1")) is True
    t = c.store.task("crash", "GP-1")
    assert t["state"] == S.READY and "auto_heal" not in t["data"]
    assert any(e["kind"] == "owner_fixed" for e in c.store.events("crash"))
    assert len(started) == 2


def test_a_busy_studio_is_checked_again_soon(tmp_path, monkeypatch):
    c, P, clock = _c(tmp_path, monkeypatch)
    log = AH._check_log(P, "GP-1")
    os.makedirs(os.path.dirname(log), exist_ok=True)
    with open(log, "w", encoding="utf-8") as f:
        f.write("PLACE CHECK BUSY: studio.lock is held: gate\n")
    monkeypatch.setattr(AH, "pid_alive", lambda pid: False)
    data = {"auto_heal": {"owner": True, "check_ts": clock[0] - 5, "check_pid": 1}}
    t = c.store.task("crash", "GP-1")
    assert AH._owner_check(c, P, t, dict(data), data["auto_heal"]) is True
    ah = c.store.task("crash", "GP-1")["data"]["auto_heal"]
    assert ah["retry_at"] == clock[0] + AH.OWNER_BUSY_S and "check_ts" not in ah


def test_a_check_that_hangs_is_killed_and_its_lease_given_back(tmp_path, monkeypatch):
    from foundry_coordinator import studio_calls
    c, P, clock = _c(tmp_path, monkeypatch)
    c.store.approve("crash", "GP-2", [], "test")
    assert c.store.acquire(["studio:crash"], "crash", "GP-1") is None
    killed = []
    monkeypatch.setattr(studio_calls, "_kill_tree", lambda pid: killed.append(pid))
    monkeypatch.setattr(AH, "pid_alive", lambda pid: True)
    c._place_checks = {999: {"proc": _Proc(999), "project": "crash", "task": "GP-1",
                             "leases": ["studio:crash"]}}
    data = {"auto_heal": {"owner": True, "check_ts": clock[0] - AH.OWNER_CHECK_MAX_S - 1,
                          "check_pid": 999, "check_leases": ["studio:crash"]}}
    t = c.store.task("crash", "GP-1")
    assert AH._owner_check(c, P, t, dict(data), data["auto_heal"]) is True
    assert killed == [999] and not c.store.holds("crash", "GP-1") and not c._place_checks
    ah = c.store.task("crash", "GP-1")["data"]["auto_heal"]
    assert ah["retry_at"] == clock[0] + AH.OWNER_RECHECK_S and "no answer" in ah["last_check"]
    assert "check_leases" not in ah


def test_a_check_from_before_a_restart_is_never_killed_by_its_pid(tmp_path, monkeypatch):
    from foundry_coordinator import studio_calls
    c, P, clock = _c(tmp_path, monkeypatch)
    monkeypatch.setattr(studio_calls, "_kill_tree", lambda pid: pytest.fail("killed"))
    monkeypatch.setattr(AH, "pid_alive", lambda pid: True)               # a reused pid
    data = {"auto_heal": {"owner": True, "check_ts": clock[0] - 10, "check_pid": 777}}
    t = c.store.task("crash", "GP-1")
    assert AH._owner_check(c, P, t, dict(data), data["auto_heal"]) is True   # waits
    data["auto_heal"]["check_ts"] = clock[0] - AH.OWNER_CHECK_MAX_S - 1
    assert AH._owner_check(c, P, t, dict(data), data["auto_heal"]) is True   # read, not killed
    assert "check_pid" not in c.store.task("crash", "GP-1")["data"]["auto_heal"]


def test_an_ok_check_is_written_off_the_task_at_once(tmp_path, monkeypatch):
    c, P, clock = _c(tmp_path, monkeypatch)
    log = AH._check_log(P, "GP-1")
    os.makedirs(os.path.dirname(log), exist_ok=True)
    with open(log, "w", encoding="utf-8") as f:
        f.write("PLACE CHECK OK\n")
    monkeypatch.setattr(AH, "pid_alive", lambda pid: False)
    data = {"auto_heal": {"owner": True, "check_ts": clock[0] - 5, "check_pid": 1}}
    t = c.store.task("crash", "GP-1")
    assert AH._owner_check(c, P, t, dict(data), data["auto_heal"]) is False
    ah = c.store.task("crash", "GP-1")["data"]["auto_heal"]
    assert "check_pid" not in ah and "check_ts" not in ah     # held next tick: nothing to kill


def test_a_retry_during_a_check_ends_it_and_frees_studio(tmp_path, monkeypatch):
    from foundry_coordinator import studio_calls
    c, P, clock = _c(tmp_path, monkeypatch)
    _run(c.store, "s1")
    c.store.transition("crash", "GP-1", S.BLOCKED, {"blocker": "needs the owner (x)"})
    assert c.store.acquire(["studio:crash"], "crash", "GP-1") is None
    c.store.update_task("crash", "GP-1", data={"auto_heal": {"owner": True, "check_pid": 5,
                                                             "check_ts": clock[0]}})
    killed = []
    monkeypatch.setattr(studio_calls, "_kill_tree", lambda pid: killed.append(pid))
    c._place_checks = {5: {"proc": _Proc(5), "project": "crash", "task": "GP-1",
                           "leases": ["studio:crash"]}}
    AH.sweep_checks(c)
    assert killed == [] and c._place_checks                             # still waited for
    c.store.transition("crash", "GP-1", S.READY, {"resolution": "retry"})   # the owner's Retry
    AH.sweep_checks(c)
    assert killed == [5] and not c._place_checks and not c.store.holds("crash", "GP-1")


def test_no_place_check_starts_while_a_gate_has_studio(tmp_path, monkeypatch):
    c, P, clock = _c(tmp_path, monkeypatch)
    c.store.approve("crash", "GP-2", [], "test")
    assert c.store.acquire(["studio:crash"], "crash", "GP-2") is None     # another sprint's
    monkeypatch.setattr(AH.subprocess, "Popen", lambda *a, **k: pytest.fail("started"))
    t = c.store.task("crash", "GP-1")
    assert AH._owner_check(c, P, t, {"auto_heal": {"owner": True}}, {"owner": True}) is True
    ah = c.store.task("crash", "GP-1")["data"]["auto_heal"]
    assert ah["retry_at"] == clock[0] + AH.OWNER_BUSY_S and "GP-2" in ah["last_check"]


def test_a_failed_push_is_pushed_again_never_rojo_or_studio(tmp_path, monkeypatch):
    c, P, clock = _c(tmp_path, monkeypatch)
    monkeypatch.setattr(AH, "_studio_sync", lambda c, P: "mcp_push")
    from foundry_coordinator import slots
    monkeypatch.setattr(slots, "slot_for", lambda c, P: None)
    monkeypatch.setattr(AH, "request_studio_reopen", lambda *a: pytest.fail("reopened"))
    out = AH.repair(c, P, c.store.task("crash", "GP-1"), "studio_push_failed", "restart")
    assert [r["repair"] for r in out if r["repair"] != "clear_stale_runner_lock"] == ["repush"]
    monkeypatch.setattr(slots, "slot_for", lambda c, P: {"id": "s1"})
    monkeypatch.setattr(slots, "resync", lambda *a, **k: pytest.fail("slot resynced"))
    for sig in ("slot_moved", "slot_record"):
        assert AH.repair(c, P, c.store.task("crash", "GP-1"), sig, "verify") == []


def test_wrong_classes_go_to_the_owner_and_are_never_deleted(tmp_path, monkeypatch):
    c, P, clock = _c(tmp_path, monkeypatch)
    monkeypatch.setattr(AH, "_can_check", lambda c, P: True)
    _stop(c, P, "scripted Studio gate: " + CLASS)
    t = c.store.task("crash", "GP-1")
    assert t["blocker"].startswith("needs the owner (class_conflict)")
    assert "auto_heal" not in t["data"]                                  # no place check for it


# ---- hand edits: the owner's answer is waited for, never counted -------------------------

def test_edits_waiting_reads_the_branch_the_stop_names(monkeypatch):
    from foundry_coordinator import studio_edits
    items = [{"branch": "studio-edits/ws-1-abc", "state": "open"}]
    monkeypatch.setattr(studio_edits, "items_for", lambda P: items)
    assert AH.edits_waiting(None, HAND) is True
    items[0]["branch"] = "studio-edits/other"
    assert AH.edits_waiting(None, HAND) is False                         # ours was answered
    items.clear()
    assert AH.edits_waiting(None, "no branch here") is None

    def broken(P):
        raise OSError("held")
    monkeypatch.setattr(studio_edits, "items_for", broken)
    assert AH.edits_waiting(None, HAND) is None


def test_a_sprint_held_by_hand_edits_waits_then_runs_again(tmp_path, monkeypatch):
    from foundry_coordinator import studio_edits
    c, P, clock = _c(tmp_path, monkeypatch)
    items = [{"branch": "studio-edits/ws-1-abc", "state": "open"}]
    monkeypatch.setattr(studio_edits, "items_for", lambda P: items)
    _stop(c, P, "scripted Studio gate: " + HAND)
    t = c.store.task("crash", "GP-1")
    ah = t["data"]["auto_heal"]
    assert t["state"] == S.BLOCKED and ah["signature"] == "hand_edits" and ah["wait_since"]
    assert t["blocker"].startswith("waiting for the owner's answer on Studio hand edits")
    assert not (t["data"].get("auto_heal_counts") or {})                 # never counted
    clock[0] += AH.WAIT_RECHECK_S
    assert AH.step(c, P, t) is True
    t = c.store.task("crash", "GP-1")
    assert t["state"] == S.BLOCKED and "the sprint runs again once it is answered" in \
        t["next_action"]
    assert not _notices(c)                                               # the Inbox item asks
    items.clear()                                                        # the owner answered
    clock[0] += AH.WAIT_RECHECK_S
    assert AH.step(c, P, c.store.task("crash", "GP-1")) is True
    assert c.store.task("crash", "GP-1")["state"] == S.READY


def test_an_unreadable_edits_record_lets_the_stop_go_on(tmp_path, monkeypatch):
    from foundry_coordinator import studio_edits

    def broken(P):
        raise OSError("held")
    c, P, clock = _c(tmp_path, monkeypatch)
    monkeypatch.setattr(studio_edits, "items_for", broken)
    assert _stop(c, P, "scripted Studio gate: " + HAND) is None


def test_owner_stops_ask_for_no_repair_on_the_host(tmp_path, monkeypatch):
    c, P, clock = _c(tmp_path, monkeypatch)
    for sig in ("hand_edits", "place_instances", "class_conflict", "record_held"):
        assert AH.repair(c, P, c.store.task("crash", "GP-1"), sig, "restart") == []


# ---- the sprint's own files go back to its session ------------------------------------------

def test_the_own_file_markers_match_the_gate_texts(tmp_path):
    from foundry_coordinator.projects.roblox import studio_gate as G
    from foundry_coordinator.studio_calls import OWN_FILE_MARKERS
    repo = tmp_path / "g"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "tests").mkdir()
    texts = []
    for body in ("{not json", json.dumps({"x": 1}), json.dumps({"instances": [5]}),
                 json.dumps({"instances": ["A.b"] * (G.MAX_PLACE_INSTANCES + 1)})):
        (repo / "tests" / "place_instances.json").write_text(body, encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
                        "commit", "-qm", "x", "--allow-empty"], check=True)
        with pytest.raises(G.GateTooling) as e:
            G.place_instances(str(repo))
        texts.append(str(e.value))
    for x in texts:
        assert any(m in x for m in OWN_FILE_MARKERS), x
    assert not any(m in MISSING for m in OWN_FILE_MARKERS)              # the owner's, not these
    assert any(m in "Studio push (mcp_push) cannot write model files, and these are under "
               "test: a.rbxm" for m in OWN_FILE_MARKERS)


# ---- slots -----------------------------------------------------------------------------

def test_a_reseed_that_keeps_failing_raises_one_alert(tmp_path):
    from foundry_coordinator import slot_pool as SP
    store = Store(str(tmp_path / "c.sqlite"))
    c = SimpleNamespace(store=store)
    P = SimpleNamespace(id="crash")

    def fail(n):
        for _ in range(n):
            st = SP.reseeds(store, "crash").get("s1") or {}
            SP.set_reseed(store, "crash", "s1", state="reseeding",
                          tries=int(st.get("tries") or 0) + 1)
            SP._collect(c, P, "s1", {"error": "slot doctor: no Studio", "step": "doctor"})
    SP.set_reseed(store, "crash", "s1", state="waiting", tries=0)
    fail(2)
    assert not _notices(c)
    fail(3)
    [n] = _notices(c, "slot_reseed_failing")
    assert "s1" in n["detail"]["title"] and "slot doctor: no Studio" in n["detail"]["text"]
    SP.set_reseed(store, "crash", "s1", state="reseeding")
    SP._collect(c, P, "s1", {"ok": True})                                # ready: a new run
    fail(3)
    assert len(_notices(c, "slot_reseed_failing")) == 2


class _Foundry:
    def __init__(self):
        self.reports = []

    def action_status(self, aid, source, status, detail, result=None):
        self.reports.append((aid, status, detail, result or {}))
        return {}


def test_a_refused_slot_release_is_queued_and_lands_when_it_frees(tmp_path, monkeypatch):
    from foundry_coordinator import slot_pool as SP
    from foundry_coordinator.control import ControlChannel
    store = Store(str(tmp_path / "c.sqlite"))
    P = SimpleNamespace(id="crash")
    c = SimpleNamespace(store=store, projects={"crash": P}, log=lambda m: None)
    ff = _Foundry()
    ch = ControlChannel(c, foundry=ff, source_id="coordinator:t")
    held = {"why": "crash/GP-1 holds slot:s1"}

    def release(c_, P_, slot, actor, to_project=""):
        if held["why"]:
            raise SP.SlotPoolError(held["why"])
        return {"ok": True, "detail": f"{slot} released", "unbound": [], "already": False}
    monkeypatch.setattr(SP, "release", release)
    a = {"action_id": "A1", "kind": "slot_release", "project_id": "crash",
         "payload": {"slot": "s1", "to": "other"}}
    ch._slot_action(a, "victor")
    assert ff.reports[-1][1] == "queued" and "holds slot:s1" in ff.reports[-1][2]
    assert SP.retry_queued(c, ch._report) == [] and len(ff.reports) == 1   # still held
    held["why"] = ""
    [done] = SP.retry_queued(c, ch._report)
    assert done[1] == "applied" and ff.reports[-1][:2] == ("A1", "applied")
    assert SP._queue(store) == []
    # main_slot is the owner's: refused at once, never queued
    held["why"] = "it is crash's [studio] main_slot: point main_slot elsewhere first"
    ch._slot_action({**a, "action_id": "A2"}, "victor")
    assert ff.reports[-1][:2] == ("A2", "rejected") and SP._queue(store) == []


def test_unfinished_track_work_is_never_queued():
    from foundry_coordinator import slot_pool as SP
    assert SP.queueable("crash/GP-1 holds slot:s1")
    assert SP.queueable("s1 is being reseeded for crash: wait for the slot doctor")
    assert not SP.queueable("track t1 has unfinished work (GP-2)")
    assert not SP.queueable("crash/GP-1 holds slot:s1; track t1 has unfinished work (GP-1)")
    assert not SP.queueable("it is crash's [studio] main_slot: point main_slot elsewhere first")


def test_a_decision_whose_report_fails_is_reported_again(tmp_path, monkeypatch):
    from foundry_coordinator import slot_pool as SP
    store = Store(str(tmp_path / "c.sqlite"))
    c = SimpleNamespace(store=store, projects={"crash": SimpleNamespace(id="crash")})
    monkeypatch.setattr(SP, "release", lambda *a, **k: {"ok": True, "detail": "released"})
    SP.queue_release(store, "crash", "s1", {"action_id": "A1", "project_id": "crash",
                                            "payload": {"slot": "s1"}}, "victor", "x")
    SP.queue_release(store, "gone", "s9", {"action_id": "A9", "project_id": "gone",
                                           "payload": {"slot": "s9"}}, "victor", "x")
    up, got = [False], []

    def report(a, st, d, r):
        got.append((a["action_id"], st))
        return up[0]
    SP.retry_queued(c, report)
    assert sorted(got) == [("A1", "applied"), ("A9", "failed")]       # a project not loaded
    assert len(SP._queue(store)) == 2                                   # kept: not reported
    up[0], got[:] = True, []
    monkeypatch.setattr(SP, "release", lambda *a, **k: pytest.fail("released twice"))
    SP.retry_queued(c, report)
    assert sorted(got) == [("A1", "applied"), ("A9", "failed")]       # the same decisions
    assert SP._queue(store) == []
    # a new order for the slot never drops a decision still to report
    up[0] = False
    monkeypatch.setattr(SP, "release", lambda *a, **k: {"ok": True, "detail": "released"})
    SP.queue_release(store, "crash", "s1", {"action_id": "B1", "project_id": "crash",
                                            "payload": {"slot": "s1"}}, "victor", "x")
    SP.retry_queued(c, report)
    SP.queue_release(store, "crash", "s1", {"action_id": "B2", "project_id": "crash",
                                            "payload": {"slot": "s1"}}, "victor", "x")
    ids = sorted((x["action"]["action_id"], bool(x.get("decided"))) for x in SP._queue(store))
    assert ids == [("B1", True), ("B2", False)]


def test_a_report_the_router_never_takes_is_dropped_after_a_day(tmp_path, monkeypatch):
    from foundry_coordinator import slot_pool as SP
    store = Store(str(tmp_path / "c.sqlite"))
    c = SimpleNamespace(store=store, projects={"crash": SimpleNamespace(id="crash")})
    monkeypatch.setattr(SP, "release", lambda *a, **k: {"ok": True, "detail": "released"})
    SP.queue_release(store, "crash", "s1", {"action_id": "A1", "project_id": "crash",
                                            "payload": {"slot": "s1"}}, "victor", "x", now=0.0)
    got = []
    SP.retry_queued(c, lambda *a: got.append(1) or False, now=100.0)
    SP.retry_queued(c, lambda *a: got.append(1) or False, now=100.0 + 3600)
    assert len(got) == 2 and SP._queue(store)[0]["decided_ts"] == 100.0  # the first decision
    SP.retry_queued(c, lambda *a: got.append(1) or False, now=100.0 + SP.REPORT_KEEP_S + 1)
    assert len(got) == 2 and SP._queue(store) == []


def test_a_queued_release_is_refused_after_its_time(tmp_path, monkeypatch):
    from foundry_coordinator import slot_pool as SP
    store = Store(str(tmp_path / "c.sqlite"))
    c = SimpleNamespace(store=store, projects={"crash": SimpleNamespace(id="crash")})
    monkeypatch.setattr(SP, "release", lambda *a, **k: (_ for _ in ()).throw(
        SP.SlotPoolError("crash/GP-1 holds slot:s1")))
    SP.queue_release(store, "crash", "s1", {"action_id": "A1", "payload": {"slot": "s1"}},
                     "victor", "x", now=1000.0)
    got = []
    SP.retry_queued(c, lambda a, st, d, r: got.append((st, d)), now=1000.0 + 3600)
    assert got == []
    SP.retry_queued(c, lambda a, st, d, r: got.append((st, d)),
                    now=1000.0 + SP.RELEASE_QUEUE_MAX_S + 1)
    assert got[0][0] == "rejected" and "still refused after" in got[0][1]


def test_refused_hand_backs_raise_one_alert_each(tmp_path, monkeypatch):
    from foundry_coordinator import studio_edits as SE
    repo = tmp_path / "g"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    SE._note_refused(str(repo), "slot-2", [("e1", "its branch could not be fetched"),
                                           ("e2", "not an item this slot's push makes (the "
                                                  "slot's Foundry is older than v0.181.329: "
                                                  "update the slot's Foundry)")])
    SE._note_refused(str(repo), "slot-2", [("e1", "its branch could not be fetched")])
    store = Store(str(tmp_path / "c.sqlite"))
    c = SimpleNamespace(store=store)
    P = SimpleNamespace(id="crash")
    monkeypatch.setattr(SE, "applies", lambda P: True)
    monkeypatch.setattr(SE, "_repo", lambda P: str(repo))
    SE.refused_notice(c, P)
    SE.refused_notice(c, P)
    ns = sorted(n["detail"]["text"] for n in _notices(c, "studio_edits_refused"))
    assert len(ns) == 2
    assert any("foundry-slot update" in x for x in ns)
    assert any("check who can reach the slot" in x for x in ns)


# ---- leases and refusals --------------------------------------------------------------

def test_a_lease_the_router_refuses_for_good_is_told_apart(tmp_path):
    from foundry_coordinator import agent_lease as AL
    store = Store(str(tmp_path / "c.sqlite"))
    store.approve("crash", "GP-1", [], "test")
    ans = {"granted": False, "wait": False, "reason": "persona X does not exist or is disabled"}
    P = SimpleNamespace(id="crash", foundry=SimpleNamespace(agent_lease=lambda *a: dict(ans),
                                                            agent_lease_release=lambda *a: None))
    e = SimpleNamespace(store=store)
    with pytest.raises(AL.AgentRefused, match="refused: persona X"):
        AL.ask(e, P, "GP-1", "a1", "implementer", "X")
    ans["wait"] = True
    with pytest.raises(AL.AgentWait) as w:
        AL.ask(e, P, "GP-1", "a1", "implementer", "X")
    assert not isinstance(w.value, AL.AgentRefused)


def _fake_engine(tmp_path):
    from foundry_coordinator.engine import Coordinator
    store = Store(str(tmp_path / "c.sqlite"))
    store.approve("crash", "GP-1", [], "test")
    _run(store, "s1")
    now = [1000.0]
    f = SimpleNamespace(store=store, clock=lambda: now[0], blocked=[],
                        frontier=SimpleNamespace(on_refusal=lambda *a: None),
                        _release_session=lambda P, t: None)
    for k in ("BACKEND_CLOSED_ALERT_N", "BACKEND_CLOSED_WINDOW_S", "BACKEND_CLOSED_QUIET_S"):
        setattr(f, k, getattr(Coordinator, k))
    f._owner_notice = lambda *a: Coordinator._owner_notice(f, *a)
    f._backend_closed_count = lambda *a: Coordinator._backend_closed_count(f, *a)
    f._block = lambda P, t, why: f.blocked.append(why)
    return Coordinator, f, now


def test_the_refusal_code_is_read(tmp_path):
    from foundry_coordinator.adapters.denial import foundry_denial
    d = foundry_denial('{"error": {"code": "persona_disabled", "foundry_category": "config"}}')
    assert d["category"] == "config" and d["code"] == "persona_disabled"
    assert foundry_denial('"foundry_category": "route" agent_backend_closed')["code"] == \
        "agent_backend_closed"


def test_a_disabled_persona_goes_to_the_owner_without_a_lead_case(tmp_path):
    Coordinator, f, now = _fake_engine(tmp_path)
    P = SimpleNamespace(id="crash")
    t = f.store.task("crash", "GP-1")
    Coordinator._on_denial(f, P, t, {"category": "config", "code": "persona_disabled"},
                           "persona Foundry-Kilo-Frontier is disabled", "IMPLEMENTING", "s1")
    t = f.store.task("crash", "GP-1")
    assert t["state"] == S.BLOCKED and "persona is disabled" in t["blocker"] and not f.blocked
    [n] = _notices(f, "persona_disabled")
    assert "Enable it on Personas" in n["detail"]["text"]
    # any other config refusal still takes the ordinary stop
    f.store.transition("crash", "GP-1", S.READY, {"resolution": "retry"})
    _run(f.store, "s2", ready=False)
    Coordinator._on_denial(f, P, f.store.task("crash", "GP-1"), {"category": "config"},
                           "no such persona", "IMPLEMENTING", "s2")
    assert f.blocked and "no such persona" in f.blocked[0]


def test_a_backend_that_keeps_closing_raises_one_alert(tmp_path):
    Coordinator, f, now = _fake_engine(tmp_path)
    P = SimpleNamespace(id="crash")
    for i in range(5):
        Coordinator._backend_closed_count(f, P, "GP-1", "agent_backend_closed")
        now[0] += 60
    [n] = _notices(f, "backend_closed")
    assert "refused 3 calls" in n["detail"]["text"]
    now[0] += Coordinator.BACKEND_CLOSED_WINDOW_S + 1                   # an old run is forgotten
    Coordinator._backend_closed_count(f, P, "GP-1", "agent_backend_closed")
    assert len(_notices(f, "backend_closed")) == 1


def test_an_owner_notice_is_raised_once_per_reason(tmp_path):
    Coordinator, f, now = _fake_engine(tmp_path)
    P = SimpleNamespace(id="crash")
    for why in ("a", "a", "b"):
        Coordinator._owner_notice(f, P, "GP-1", "agent_refused", why, "t", "x")
    assert len(_notices(f, "agent_refused")) == 2


# ---- a kit branch that cannot land is made again -----------------------------------------

def test_a_kit_branch_that_cannot_land_is_made_again_once(tmp_path, monkeypatch):
    from foundry_coordinator import kit_upgrade, prep_queue as PQ
    store = Store(str(tmp_path / "c.sqlite"))
    c = SimpleNamespace(store=store, log=lambda m: None)
    P = SimpleNamespace(id="crash", profile=SimpleNamespace(workspace=str(tmp_path)))
    added = []

    def add(c_, pid, kind, msg, source="", body="", actor=""):
        added.append((pid, kind, source, actor))
        return {"id": f"E{len(added) + 1}"}
    monkeypatch.setattr(PQ, "add", add)
    calls = []

    def run(a, out=print, queue=None):
        calls.append(a.repo)
        out("KIT BRANCH kit/upgrade-1.2.0-x")
        queue(f"kit/upgrade-1.2.0-n{len(calls)}", "kit: upgrade", "body")
        return 0
    monkeypatch.setattr(kit_upgrade, "run", run)
    e = {"id": "E1", "kind": "branch", "source": "kit/upgrade-1.1.0-a"}
    assert PQ._kit_requeue(c, P, e, "merge conflict in docs/RULES.md") == "E2"
    assert added == [("crash", "branch", "kit/upgrade-1.2.0-n1", "coordinator")]
    assert PQ._kit_requeue(c, P, e, "again") == ""                      # once per entry
    # the branch the requeue made fails too: the owner's alert, no third branch
    e2 = {"id": "E2", "kind": "branch", "source": "kit/upgrade-1.2.0-n1"}
    assert PQ._kit_requeue(c, P, e2, "conflict") == ""
    assert PQ._kit_requeue(c, P, {"id": "E3", "kind": "branch", "source": "feature/x"},
                           "x") == ""
    assert len(calls) == 1


# ---- the Studio import nobody ran ------------------------------------------------------

def test_the_studio_import_not_run_is_one_inbox_notice(tmp_path, monkeypatch):
    from foundry_coordinator import studio_edits as SE
    store = Store(str(tmp_path / "c.sqlite"))
    store.approve("crash", "GP-1", [], "test")
    c = SimpleNamespace(store=store)
    P = SimpleNamespace(id="crash")
    monkeypatch.setattr(SE, "items_for", lambda P: [])
    monkeypatch.setattr(SE, "import_required", lambda P: True)
    wait = {"why": SE.IMPORT_NOT_RUN + " in Studio ..."}
    monkeypatch.setattr(SE, "_import_wait", lambda P: wait["why"])
    for _ in range(3):
        assert SE.hold(c, P, store.task("crash", "GP-1"), None).startswith(SE.IMPORT_NOT_RUN)
    assert len(_notices(c, "studio_import_needed")) == 1
    wait["why"] = ""                                                     # landed
    assert SE.hold(c, P, store.task("crash", "GP-1"), SimpleNamespace(scope=[])) == ""
    wait["why"] = SE.IMPORT_NOT_RUN + " ..."
    SE.hold(c, P, store.task("crash", "GP-1"), None)
    assert len(_notices(c, "studio_import_needed")) == 2


# ---- the gate's place-check command ------------------------------------------------------

def test_place_check_answers_ok_missing_and_busy(game, monkeypatch, tmp_path):  # noqa: F811
    from foundry_coordinator.projects.roblox import studio_gate as G
    from tests.coordinator.test_place_instances_v330 import PlaceStudio, _list
    monkeypatch.setenv("AU_LOCK_DIR", str(tmp_path / "locks"))
    _list(game, [["Workspace", "Map"], "ServerStorage.Enemies"])
    out = []
    rc = G.main(["--repo", str(game), "--sync", "mcp_push", "place-check"], out=out.append,
                official=PlaceStudio(models=[("Workspace", "Map")]), community=object())
    assert rc == 1 and out[-1].startswith("PLACE CHECK MISSING") and "Enemies" in out[-1]
    assert not (tmp_path / "locks" / "studio.lock").exists()                # released
    out = []
    rc = G.main(["--repo", str(game), "--sync", "mcp_push", "place-check"], out=out.append,
                official=PlaceStudio(models=[("Workspace", "Map"), ("ServerStorage", "Enemies")]),
                community=object())
    assert rc == 0 and out[-1] == "PLACE CHECK OK"
    (tmp_path / "locks").mkdir(exist_ok=True)
    (tmp_path / "locks" / "studio.lock").write_text("victor 2026-12-15T00:00:00Z X gate\n")
    out = []
    rc = G.main(["--repo", str(game), "--sync", "mcp_push", "place-check"], out=out.append,
                official=PlaceStudio(), community=object())
    assert rc == 2 and out[-1].startswith("PLACE CHECK BUSY")


# ---- the fast lane: the sprint's own files go back to the same session --------------------

def test_the_sprints_own_files_go_back_to_its_session(env):  # noqa: F811
    from tests.coordinator.test_fast_lane import GREEN, drive, events
    own = {"result": "ERROR", "error": "Studio push (mcp_push) cannot write model files, and "
           "these are under test: assets/Tree.rbxm. Models live in the place"}
    e = env([own, GREEN])
    e.c.approve("game", "T1", [], "victor")
    t = drive(e, lambda t: any("Studio gate did not run" in x[2] for x in e.client.log))
    sid, _persona, text = e.client.log[-1]
    assert "cannot write model files" in text and sid == t["session_id"]
    assert t["sessions"] == 1 and not t["data"].get("recovery_case")
    assert events(e, "fast_lane_own_files") and not events(e, "fast_lane_gate_error")
    t = drive(e, lambda t: t["state"] == S.COMPLETE)
    assert t["sessions"] == 1


# ---- what the Control Center says about a stop the coordinator handles ----------------------

def test_a_scheduled_retry_or_wait_is_not_a_needs_you_stop():
    from foundry_coordinator.situation import situation
    blk = "auto-heal 1/2 (rojo): re-running the gate/checks in 60 s; was: Rojo stale"
    t = {"state": "BLOCKED", "blocker": blk, "next_action": blk,
         "data": {"auto_heal": {"blocker": blk, "retry_at": 1}}}
    s = situation(t)
    assert s["who"] == "coordinator" and s["code"] == "RETRYING"
    t["data"]["auto_heal"]["wait_since"] = 1
    assert situation(t)["code"] == "WAITING"
    t["data"]["auto_heal"]["signature"] = "hand_edits"                  # the owner answers
    assert situation(t)["who"] == "human" and "Inbox" in situation(t)["label"]
    t["data"]["auto_heal"].pop("wait_since")                            # answered: a retry
    assert situation(t)["who"] == "coordinator"
    t["data"]["auto_heal"].pop("signature")
    t["data"]["auto_heal"]["owner"] = True                              # the owner must act
    assert situation(t)["who"] == "human" and "Studio" in situation(t)["label"]
    t["data"]["auto_heal"] = {"blocker": "something else"}              # blocked again since
    assert situation(t)["who"] == "human"
