"""v0.181.373: a fault of the Studio harness is not a fault of the game (gate_faults.py)."""
import json
from types import SimpleNamespace

import pytest

from foundry_coordinator import gate_faults as GF
from foundry_coordinator import quality as Q
from foundry_coordinator import states as S
from foundry_coordinator.automation import set_live
from tests.coordinator import test_studio_calls as TS
from tests.coordinator.test_studio_calls import env as studio  # noqa: F401

ON = "[automation]\ngate_faults = true\nquality_records = true\n"
SYNC = "PRE-PLAY host.live_hash: Studio's loaded sources are not HEAD's (live=old)"


def prompts(e):
    return [x for _, x in e.client.log if "Scripted Studio gate: GATE" in x]


def rows(e):
    return {r["row"]: dict(r) for r in e.c.store.q("SELECT * FROM gate_flips")}


def test_a_red_row_runs_once_more_and_a_flip_gets_an_owner(studio):  # noqa: F811
    e = studio([{"result": "FAIL"}, {"result": "PASS"}], extra=ON)
    t = TS.drive(e, lambda t: t["state"] == S.COMPLETE)
    [again] = TS.events(e, "studio_calls_again")
    assert json.loads(again["detail"])["rows"] == ["S46"]
    assert len(TS.events(e, "studio_calls_started")) == 2
    [done] = [json.loads(x["detail"]) for x in TS.events(e, "studio_calls_done")]
    assert done["result"] == "PASS" and [f["row"] for f in done["flips"]] == ["S46"]
    [p] = prompts(e)                                    # the red run asked no session for anything
    assert "GATE T1 PASS" in p and "S46: it has no owner yet: leave it" in p
    r = rows(e)["S46"]
    assert r["state"] == "open" and r["times"] == 1 and json.loads(r["tasks"]) == ["T1"]
    assert t["sessions"] == 1
    # no session worked on the red run: not a streak
    assert e.c.store.q("SELECT * FROM gate_streaks") == []


def test_red_twice_is_real(studio):  # noqa: F811
    e = studio([{"result": "FAIL"}, {"result": "FAIL"}, {"result": "PASS"}], extra=ON)
    TS.drive(e, lambda t: t["state"] == S.COMPLETE)
    assert ["PASS" in p.split("\n")[0] or "GATE T1 PASS" in p for p in prompts(e)] == [False, True]
    assert len(TS.events(e, "studio_calls_again")) == 1 and rows(e) == {}
    [s] = e.c.store.q("SELECT * FROM gate_streaks")
    assert s["fails"] == 1 and s["changed"] == "product"    # src/a.txt was changed for it
    m = GF.measure(e.c.store, e.c.projects["game"], ["T1"])
    assert m["value"] == 0.0 and m["of"] == 1
    assert {"label": "red gates run once more, unchanged", "n": 1} in m["parts"]


def test_a_rerun_that_cannot_run_leaves_the_first_result(studio):  # noqa: F811
    e = studio([{"result": "FAIL"}, {"result": "ERROR", "error": "boom"}, {"result": "PASS"}], extra=ON)
    TS.drive(e, lambda t: t["state"] == S.COMPLETE)
    first = prompts(e)[0]
    assert "GATE T1 FAIL" in first and "S46" in first
    assert len(TS.events(e, "studio_calls_again_failed")) == 1
    assert not TS.events(e, "studio_calls_error")


def test_a_sync_fault_is_repaired_and_asked_again(studio, monkeypatch):  # noqa: F811
    from foundry_coordinator import autoheal as AH
    seen = []
    monkeypatch.setattr(AH, "repair", lambda c, P, t, sig, action: seen.append((sig, t["blocker"])) or [])
    e = studio([{"result": "ERROR", "error": SYNC}, {"result": "PASS"}], extra=ON)
    at = []
    t = TS.drive(e, lambda t: at.append(e.now[0]) or t["state"] == S.COMPLETE)
    assert seen == [("rojo_stale", SYNC)] and t["sessions"] == 1
    assert len(TS.events(e, "studio_calls_sync_retry")) == 1 and not TS.events(e, "studio_calls_error")
    starts = [r["ts"] for r in TS.events(e, "studio_calls_started")]
    assert len(starts) == 2


def test_the_third_sync_fault_stops_the_sprint(studio, monkeypatch):  # noqa: F811
    from foundry_coordinator import autoheal as AH
    monkeypatch.setattr(AH, "repair", lambda *a: [])
    e = studio([{"result": "ERROR", "error": SYNC}], extra=ON + "self_repair = false\n")
    TS.drive(e, lambda t: bool(TS.events(e, "studio_calls_error")))
    assert len(TS.events(e, "studio_calls_sync_retry")) == GF.SYNC_TRIES
    assert len(TS.events(e, "studio_calls_started")) == GF.SYNC_TRIES + 1


def test_off_changes_nothing(studio):  # noqa: F811
    e = studio([{"result": "FAIL"}, {"result": "PASS"}])
    TS.drive(e, lambda t: t["state"] == S.COMPLETE)
    assert len(prompts(e)) == 2 and not TS.events(e, "studio_calls_again")
    assert "flips" not in json.loads(TS.events(e, "studio_calls_done")[-1]["detail"])
    assert not e.c.store.q("SELECT name FROM sqlite_master WHERE name='gate_flips'")


def test_what_is_not_run_again(studio):  # noqa: F811
    e = studio([{"result": "PASS"}], extra=ON)
    P, t = e.c.projects["game"], TS.task(e)
    out = {"result": "FAIL", "failures": [{"row": "S1"}], "run_id": "r", "stage": "done"}
    assert GF.once_more(e.c, P, t, {"req": {"rerun": "all"}}, out, "x")["req"]["rerun"] == "failed"
    ask = lambda run=None, **k: GF.once_more(e.c, P, t, run or {"req": {}}, {**out, **k}, "x")  # noqa: E731
    assert ask()["req"]["rerun"] == "failed"
    assert ask(stage="host") is None and ask(failures=[]) is None
    assert ask(failures=[{"row": f"S{n}"} for n in range(GF.MAX_ROWS + 1)]) is None
    assert ask({"req": {}, "again": {"outcome": {}}}) is None and ask({"req": {}, "cli": True}) is None
    assert ask({"req": {}, "track": "ui"})["track"] == "ui"


@pytest.fixture
def kept(studio):  # noqa: F811
    e = studio([{"result": "PASS"}], extra=ON)
    P = e.c.projects["game"]
    P.adapter.expectation_rows = lambda path, text: {"S9": {"rest": {"file": "checks/T1_check"}}}
    repo = e.repo

    def commit(text):
        (repo / "tests" / "checks").mkdir(parents=True, exist_ok=True)
        (repo / "tests" / "RegressionIndex.lua").write_text("return {}\n")
        (repo / "tests" / "checks" / "T1_check.lua").write_text(text)
        TS.git(repo, "add", "-A")
        TS.git(repo, "commit", "-q", "-m", "T1: a check")
        return P.ws.head()
    return SimpleNamespace(e=e, P=P, commit=commit, t=TS.task(e))


def _note(k, was_red, verdicts, head=None, was_head=None):
    """`was_red` rows failed at `was_head`; then this gate at `head`."""
    head = head or k.P.ws.head()
    reds = {x: {"head": was_head or head, "run_id": "r0"} for x in was_red}
    out, k.reds = GF.note(k.e.c, k.P, k.t, reds, {"head": head, "run_id": "r"},
                          {"rows": {x: {"verdict": v, "fresh": f} for x, (v, f) in verdicts.items()}})
    return out


def test_a_flip_ends_after_steady_runs_only(kept):
    k = kept
    k.commit("one")
    [f] = _note(k, ["S9"], {"S9": ("PASS", True)})
    assert f == {"row": "S9", "file": "tests/checks/T1_check.lua", "owner": "T1", "times": 1}
    assert "yours: make it steady" in GF.text("T1", [f]) and "belongs to T1" in GF.text("T2", [f])
    [f] = _note(k, ["S9"], {"S9": ("PASS", True)})
    assert f["times"] == 2 and k.reds == {}
    _note(k, [], {"S9": ("PASS", False)})                  # carried: not a run of it
    assert rows(k.e)["S9"]["passes"] == 0
    for _ in range(GF.STEADY - 1):
        _note(k, [], {"S9": ("PASS", True)})
    assert _note(k, [], {"S9": ("FAIL", True)}) == [] and rows(k.e)["S9"]["passes"] == 0     # from the start
    for _ in range(GF.STEADY):
        assert rows(k.e)["S9"]["state"] == "open"
        _note(k, [], {"S9": ("PASS", True)})
    assert rows(k.e)["S9"]["state"] == "closed"
    [f] = _note(k, ["S9"], {"S9": ("PASS", True)})
    assert f["times"] == 1                                  # a new story
    k.commit("two")                                         # one pass of another check says little
    for _ in range(GF.STEADY_CHANGED):
        assert rows(k.e)["S9"]["state"] == "open"
        _note(k, [], {"S9": ("PASS", True)})
    assert rows(k.e)["S9"]["why"] == "it passed 3 runs in a row after its check was changed"
    [shown] = Q.build(k.e.c.store, k.P)["flips"]
    assert shown["row"] == "S9" and shown["owner"] == "T1" and shown["tasks"] == ["T1"]
    set_live(k.P, "quality_records", False)       # the page shows them without the records
    assert Q.build(k.e.c.store, k.P)["flips"] == [shown]
    set_live(k.P, "gate_faults", False)
    assert Q.build(k.e.c.store, k.P) == {"on": False}


def test_what_is_no_flip(kept):
    a = kept.commit("one")
    b = kept.commit("two")
    assert _note(kept, ["S9"], {"S9": ("PASS", True)}, head=b, was_head=a) == []         # changed since
    assert _note(kept, ["S9"], {"S9": ("PASS", False)}, head=b, was_head=b) == []        # carried
    assert kept.reds == {"S9": {"head": b, "run_id": "r0"}}                              # still the last word on it
    assert _note(kept, [], {"S9": ("UNKNOWN", False), "S8": ("FAIL", True)}, head=b) == []
    assert kept.reds == {"S8": {"head": b, "run_id": "r"}}                               # S9 never ran


def test_notes_and_plans_between_two_gates_are_the_same_code(kept):
    a = kept.commit("one")
    (kept.e.repo / "docs").mkdir(exist_ok=True)
    (kept.e.repo / "docs" / "notes.md").write_text("x")
    TS.git(kept.e.repo, "add", "-A")
    TS.git(kept.e.repo, "commit", "-q", "-m", "T9: this row belongs to T1 says a note")
    assert len(_note(kept, ["S9"], {"S9": ("PASS", True)}, was_head=a)) == 1


def test_an_owner_is_who_committed_it_not_who_is_mentioned(kept):
    k = kept
    k.P.adapter.expectation_rows = lambda path, text: {"S9": {"rest": {"file": "checks/other"}}}
    p = k.e.repo / "tests" / "checks"
    p.mkdir(parents=True, exist_ok=True)
    (k.e.repo / "tests" / "RegressionIndex.lua").write_text("return {}\n")
    (p / "other.lua").write_text("one")
    TS.git(k.e.repo, "add", "-A")
    TS.git(k.e.repo, "commit", "-q", "-m", "shared: a check that T1 asked for")
    assert GF.owner(k.e.c, k.P, "S9", "tests/checks/other.lua") == ""
    (p / "other.lua").write_text("two")
    TS.git(k.e.repo, "commit", "-qam", "[T1] steadier")
    assert GF.owner(k.e.c, k.P, "S9", "tests/checks/other.lua") == "T1"


def test_a_row_taken_over_from_an_older_run_is_no_second_run(studio):  # noqa: F811
    e = studio([{"result": "FAIL"}, {"result": "PASS", "rows": {"S46": {"verdict": "PASS", "fresh": False}}},
                {"result": "PASS"}], extra=ON)
    TS.drive(e, lambda t: t["state"] == S.COMPLETE)
    first = prompts(e)[0]
    assert "GATE T1 FAIL" in first and "did not play every red row again" in first and "git show" in first
    assert len(prompts(e)) == 2
    log = (e.repo / "docs" / "progress" / "T1_EVIDENCE_RAW.log").read_text()
    assert [x.split()[2] for x in log.splitlines() if x.startswith("GATE T1 ")] == ["FAIL", "PASS", "FAIL", "PASS"]


def test_another_fault_beside_the_red_row_is_told_at_once(studio):  # noqa: F811
    boot = {"id": "regression.boot", "result": "FAIL", "required": True}
    row = {"id": "regression.S46", "result": "FAIL", "required": True}
    e = studio([{"result": "FAIL", "checks": [boot, row]}, {"result": "PASS"}], extra=ON)
    TS.drive(e, lambda t: t["state"] == S.COMPLETE)
    assert not TS.events(e, "studio_calls_again") and len(prompts(e)) == 2
    assert GF._other_faults(["S46"], {"checks": [row, {**row, "id": "regression.call5"},
                                                 {**row, "id": "regression.verdict"}]}) is False


def test_a_second_run_that_gets_no_studio_gives_the_first_result(studio, monkeypatch):  # noqa: F811
    from foundry_coordinator.studio_calls import StudioCalls
    e = studio([{"result": "FAIL"}, {"result": "PASS"}], extra=ON)
    real = StudioCalls._start
    monkeypatch.setattr(StudioCalls, "_start", lambda self, P, t, pend: False if pend.get("again") else
                        real(self, P, t, pend))
    TS.drive(e, lambda t: bool(prompts(e)), step=30)
    assert "Studio was not free for it" in prompts(e)[0] and "GATE T1 FAIL" in prompts(e)[0]
    assert "again" not in (TS.sc(e).get("pending") or {})


def test_a_second_run_that_is_refused_gives_the_first_result(studio, monkeypatch):  # noqa: F811
    from foundry_coordinator import slots
    e = studio([{"result": "FAIL"}, {"result": "PASS"}], extra=ON)
    monkeypatch.setattr(slots, "studio_refusal", lambda sl: "no gate here" if TS.events(
        e, "studio_calls_again") and not TS.events(e, "studio_calls_again_failed") else "")
    TS.drive(e, lambda t: t["state"] == S.COMPLETE)
    assert "no gate here" in prompts(e)[0] and not TS.events(e, "studio_calls_error")


def test_a_restart_between_the_two_runs_loses_nothing(studio):  # noqa: F811
    e = studio([{"result": "FAIL"}, {"result": "PASS"}], extra=ON)
    TS.drive(e, lambda t: bool(TS.events(e, "studio_calls_again")))
    e.c.studio_calls._procs.clear()
    kept = json.loads(json.dumps(TS.sc(e)))["pending"]["again"]
    assert kept["v"]["failures"][0]["fail_lines"] == ["FAIL: fog missing"] and "GATE T1 FAIL" in kept["text"]
    TS.drive(e, lambda t: t["state"] == S.COMPLETE)
    assert len(prompts(e)) == 1


def test_the_sync_retry_waits_for_its_repair(studio, monkeypatch):  # noqa: F811
    from foundry_coordinator import autoheal as AH
    from foundry_coordinator import client_api
    state = {"state": "running"}
    monkeypatch.setattr(AH, "repair", lambda *a: [{"repair": "reopen_studio", "ok": True, "job": "j1"}])
    monkeypatch.setattr(AH, "fault_present", lambda *a, **k: None)
    monkeypatch.setattr(client_api, "studio_job", lambda jid: dict(state) if jid == "j1" else None)
    e = studio([{"result": "ERROR", "error": SYNC}, {"result": "PASS"}], extra=ON)
    TS.drive(e, lambda t: bool(TS.events(e, "studio_calls_sync_retry")))
    pend, c, P = TS.sc(e)["pending"], e.c, e.c.projects["game"]
    assert pend["req"]["rerun"] == "failed" and GF.sync_waits(c, P, pend)
    e.now[0] += GF.SYNC_WAIT_S + 1
    assert GF.sync_waits(c, P, pend)                        # the reopen still runs
    state["state"] = "done"
    assert not GF.sync_waits(c, P, pend)
    monkeypatch.setattr(AH, "fault_present", lambda *a, **k: True)
    assert GF.sync_waits(c, P, pend)                        # Studio is still not there
    e.now[0] += GF.FAULT_WAIT_S
    assert not GF.sync_waits(c, P, pend)


def test_the_sync_retry_asks_for_the_same_and_leaves_a_copy_by_hand_to_its_session(studio, monkeypatch):  # noqa: F811
    from foundry_coordinator import autoheal as AH
    monkeypatch.setattr(AH, "repair", lambda *a: [])
    e = studio([{"result": "PASS"}], extra=ON)
    P, t = e.c.projects["game"], TS.task(e)
    run = {"req": {"rerun": "all", "suites": ["S1"]}, "run_id": "r"}
    assert GF.sync_again(e.c, P, t, run, SYNC)["req"] == {"rerun": "all", "suites": ["S1"]}
    monkeypatch.setattr(AH, "_studio_sync", lambda c, P: "manual")
    assert GF.sync_again(e.c, P, t, run, SYNC) is None


def _verified(e, flips, result="PASS", row="S46"):
    c, P = e.c, e.c.projects["game"]
    c.store.x("UPDATE tasks SET state='VERIFYING' WHERE task_id='T1'")
    c.studio_calls._after_verify(P, TS.task(e), {"result": result, "run_id": "r9", "head": "a" * 40, "flips": [
        {"row": row, "file": "tests/x.lua", "owner": o, "times": 1} for o in flips]}, {"sprint": "T1"})
    return TS.task(e)


def test_a_flipping_check_of_its_own_goes_back_once(studio):  # noqa: F811
    e = studio([{"result": "PASS"}], extra=ON)
    TS.drive(e, lambda t: t["state"] == S.COMPLETE)
    assert _verified(e, ["T7", ""])["state"] == S.VERIFYING  # somebody else's
    t = _verified(e, ["T1"])
    assert t["state"] == S.CHANGES_REQUIRED and "S46 (tests/x.lua) failed and then passed" in t["data"]["findings"][0]
    assert _verified(e, ["T1"])["state"] == S.VERIFYING      # told already
    t = _verified(e, ["T7"], "FAIL")
    assert t["state"] == S.CHANGES_REQUIRED and "belongs to T7: leave it" in t["data"]["findings"][-1]


def test_what_a_streak_changed():
    assert GF._kind(["docs/progress/T1.md", "docs/x.png"]) == "nothing"
    assert GF._kind(["tests/checks/a.lua", "docs/a.md", "tools/gate.ps1"]) == "tests"
    assert GF._kind(["tests/checks/a.lua", "src/a.lua"]) == "product"
    assert GF._kind(["default.project.json"]) == "product"


def test_a_row_without_a_verdict_that_passes_the_second_time_is_told(studio):  # noqa: F811
    e = studio([{"result": "FAIL", "rows": {"S46": {"verdict": "UNKNOWN", "fresh": True}}}, {"result": "PASS"}], extra=ON)
    TS.drive(e, lambda t: t["state"] == S.COMPLETE)
    [done] = [json.loads(x["detail"]) for x in TS.events(e, "studio_calls_done")]
    assert [f["row"] for f in done["flips"]] == ["S46"] and rows(e)["S46"]["state"] == "open"


def test_what_the_first_run_showed_counts_as_progress(studio):  # noqa: F811
    from foundry_coordinator import progress_limits as PL
    e = studio([{"result": "FAIL"}, {"result": "PASS", "rows": {"S46": {"verdict": "PASS", "fresh": True},
                                                                  "S51": {"verdict": "PASS", "fresh": False}}}],
               extra=ON + "progress_limits = true\n[lifecycle]\nenabled = true\n")
    PL.note_gate(e.c, e.c.projects["game"], "T1", "a" * 40, {"rows": {"S51": {"verdict": "FAIL", "fresh": True}}})
    TS.drive(e, lambda t: bool(TS.events(e, "studio_calls_done")))
    assert any("S51" in g["passed"] for g in PL.gates(e.c.store, "game", "T1"))


def test_green_at_other_code_is_told_and_is_no_flip(kept):
    a, b = kept.commit("one"), kept.commit("two")
    again = {"outcome": {"head": a, "failures": [{"row": "S9"}, {"row": "S8"}]}}
    v = {"rows": {"S9": {"verdict": "PASS", "fresh": True}, "S8": {"verdict": "FAIL", "fresh": True}}}
    told = GF.other_code(kept.e.c, kept.P, "T1", again, b, v)
    assert "green now" in told and ": S9." in told
    assert len(TS.events(kept.e, "gate_rows_changed_code")) == 1
    assert GF.other_code(kept.e.c, kept.P, "T1", again, a, v) == ""


def test_a_track_does_not_reset_the_count_of_the_main_checkout(kept):
    k = kept
    k.commit("one")
    _note(k, ["S9"], {"S9": ("PASS", True)})
    _note(k, [], {"S9": ("PASS", True)})
    k.commit("the track has another copy")
    k.P.profile.__dict__["track"] = "ux"
    _note(k, [], {"S9": ("PASS", True)})
    assert (rows(k.e)["S9"]["passes"], rows(k.e)["S9"]["changed"]) == (2, 0)
    del k.P.profile.__dict__["track"]
    _note(k, [], {"S9": ("PASS", True)})
    assert (rows(k.e)["S9"]["passes"], rows(k.e)["S9"]["changed"]) == (1, 1)
