"""v0.181.370: a gate the coordinator starts uses only stored results the coordinator took in."""
import json
import os
from types import SimpleNamespace

import pytest

from foundry_coordinator import gate_results as GR
from foundry_coordinator import slots
from foundry_coordinator import states as S
from foundry_coordinator.projects.roblox import studio_gate as G
from foundry_coordinator.store import Store
from tests.coordinator.test_revamp_gate import GREEN, env, events, fl  # noqa: F401
from tests.coordinator.test_revamp_gate import drive as fl_drive
from tests.coordinator.test_studio_gate import INDEX, commit, fakes, repo  # noqa: F401


def result(head, sprint="T1", mode="sprint", **kw):
    return {"schema": 1, "sprint": sprint, "head": head, "mode": mode, "run_id": f"{sprint}-{mode}-1",
            "finished": 100.0, "result": "PASS", "checks": [
                {"id": "regression.S45", "result": "PASS", "required": True,
                 "detail": "SUITE S45 pass=1 fail=0 expect=1 VERDICT PASS"}], **kw}


def put(root, name, v, sprint="T1"):
    d = os.path.join(str(root), ".plan", "tmp", "gate", sprint)
    G.write_json(os.path.join(d, name), v)
    return v


@pytest.fixture
def store(tmp_path):
    st = Store(str(tmp_path / "state"))
    yield st
    st.conn.close()


def proj(repo, pid="game"):
    return SimpleNamespace(id=pid, profile=SimpleNamespace(workspace=str(repo)))


def gate(repo, monkeypatch, listed=None, sprint="T1", mode="sprint"):
    monkeypatch.delenv(GR.ENV, raising=False)
    if listed is not None:
        monkeypatch.setenv(GR.ENV, listed)
    g = G.Gate(str(repo), sprint, mode)
    g.head, g.index = G.default_run_cmd(["git", "rev-parse", "HEAD"], str(repo), 30)[1].strip(), \
        G.parse_regression_index(INDEX)
    return g


def test_a_result_a_session_wrote_is_not_carried(repo, store, monkeypatch):
    head = gate(repo, monkeypatch).head
    v = put(repo, f"{head[:12]}.sprint.json", result(head))
    assert gate(repo, monkeypatch).carry_plan("S45", "x")["suites"] == ["S45"]          # by hand
    listed = GR.allowed(store, proj(repo), "T1")
    assert listed == "none"
    assert gate(repo, monkeypatch, listed).carry_plan("S45", "x")["suites"] == []
    GR.record(store, "game", "T1", v)                    # the coordinator took it in
    listed = GR.allowed(store, proj(repo), "T1")
    assert gate(repo, monkeypatch, listed).carry_plan("S45", "x")["suites"] == ["S45"]
    # changed after that: another result
    put(repo, f"{head[:12]}.sprint.json", {**v, "checks": v["checks"] * 2})
    assert gate(repo, monkeypatch, listed).carry_plan("S45", "x")["suites"] == []
    # the review sheet's path is added later and changes nothing
    put(repo, f"{head[:12]}.sprint.json", {**v, "review_sheet": "a.html"})
    assert gate(repo, monkeypatch, listed).carry_plan("S45", "x")["suites"] == ["S45"]


def test_a_baseline_a_session_wrote_excuses_nothing(repo, store, monkeypatch):
    b = put(repo, "baseline.json", result("b" * 40, mode="baseline"))
    d = os.path.join(str(repo), ".plan", "tmp", "gate", "T1")
    monkeypatch.setenv(GR.ENV, "none")
    assert G.load_baseline(d, "T1") is None
    GR.record(store, "game", "T1", b)
    monkeypatch.setenv(GR.ENV, GR.allowed(store, proj(repo), "T1"))
    assert G.load_baseline(d, "T1") == b
    assert G.load_baseline(d, "T2") is None                  # another sprint's baseline


def test_a_sessions_own_failed_result_copied_to_baseline_excuses_nothing(repo, store, monkeypatch):
    """Every recorded result is on the list, failed sprint results too: only a baseline run's
    own result of this sprint counts as its baseline (copied, it keeps its own mode)."""
    failed = result("c" * 40, result="FAIL")
    GR.record(store, "game", "T1", failed)
    put(repo, "baseline.json", failed)
    d = os.path.join(str(repo), ".plan", "tmp", "gate", "T1")
    monkeypatch.setenv(GR.ENV, GR.allowed(store, proj(repo), "T1"))
    assert G.load_baseline(d, "T1") is None
    # and the coordinator does not take it for a baseline that is already there
    assert not GR.baseline_of(failed, "T1") and GR.baseline_of(result("c" * 40, mode="baseline"), "T1")


def test_another_sprints_red_run_excuses_only_when_it_was_taken_in(repo, store, monkeypatch):
    head = gate(repo, monkeypatch).head
    row = {"S45": {"verdict": "FAIL", "fresh": True, "fail_lines": ["FAIL: x"]}}
    v = put(repo, f"{head[:12]}.calls.json", result(head, "OLD", "calls", rows=row), "OLD")
    assert set(gate(repo, monkeypatch, mode="calls").preexisting_plan(["S45"], "x")) == {"S45"}
    assert gate(repo, monkeypatch, "none", mode="calls").preexisting_plan(["S45"], "x") == {}
    GR.record(store, "game", "OLD", v)
    listed = GR.allowed(store, proj(repo), "T1")
    assert set(gate(repo, monkeypatch, listed, mode="calls").preexisting_plan(["S45"], "x")) == {"S45"}
    # this sprint's own red run, copied into another sprint's folder, is still its own
    mine = result(head, "T1", "calls", rows=row)
    GR.record(store, "game", "T1", mine)
    put(repo, f"{head[:12]}.calls.json", mine, "OLD")
    listed = GR.allowed(store, proj(repo), "T1")
    assert gate(repo, monkeypatch, listed, mode="calls").preexisting_plan(["S45"], "x") == {}


def test_results_from_before_count_once_when_the_coordinator_started_their_run(repo, store):
    ours, theirs = result("a" * 40), {**result("c" * 40), "run_id": "somebody"}
    put(repo, "a.sprint.json", ours)
    put(repo, "c.sprint.json", theirs)
    # another sprint's result, or one of another commit, that names a run of ours
    put(repo, "x.calls.json", {**result("a" * 40, "T9", "calls"), "run_id": "T1-sprint-1"}, "T9")
    put(repo, "y.calls.json", {**result("9" * 40, mode="calls"), "run_id": "T1-sprint-1"})
    store.event("game", "T1", "fast_lane_gate_started", detail={"run_id": "T1-sprint-1", "head": "a" * 40})
    assert GR.allowed(store, proj(repo), "T1") == GR.digest(ours)
    late = put(repo, "d.sprint.json", result("d" * 40))          # the same run id, written later
    assert GR.digest(late) not in GR.allowed(store, proj(repo), "T1")
    assert GR.allowed(store, proj(repo, "other"), "T1") == "none"


def test_the_list_stays_short_and_starts_with_the_sprints_own(repo, store, monkeypatch):
    mine = result("e" * 40)
    GR.record(store, "game", "T1", mine)
    for i in range(60):
        GR.record(store, "game", "T2", result(f"{i:040d}", "T2"))
    monkeypatch.setattr(GR, "SLOT_MAX", 20)
    got = GR.allowed(store, proj(repo), "T1", slot=True).split(",")
    assert len(got) == 20 and got[0] == GR.digest(mine)
    assert len(GR.allowed(store, proj(repo), "T1").split(",")) == 61
    assert (GR.LOCAL_MAX + 1) * 17 < 32767


def test_the_fast_lane_records_its_results_and_hands_the_list_on(env, monkeypatch):
    e = env([GREEN])
    fast = e.c.fast_lane
    seen = []
    real = fast._spawn

    def spawn(cmd, log, run_id, results="none"):
        seen.append(("baseline" in cmd, results))
        return real(cmd, log, run_id, results)
    monkeypatch.setattr(fast, "_spawn", spawn)
    e.c.approve("game", "T1", [], "victor")
    fl_drive(e, lambda t: t["state"] == S.COMPLETE)
    [base, first] = seen[:2]
    assert base == (True, "none") and first[0] is False and first[1] != "none"   # the baseline is on it
    n = e.c.store.q("SELECT COUNT(*) AS n FROM gate_results WHERE project_id='game'")[0]["n"]
    assert n >= 2


def test_the_runner_process_gets_the_list(env, tmp_path, monkeypatch):
    fast = env([GREEN]).c.fast_lane
    out = tmp_path / "seen.txt"
    cmd = [__import__("sys").executable, "-c",
           f"import os; open({str(out)!r}, 'w').write(os.environ[{GR.ENV!r}])"]
    fast._spawn(cmd, str(tmp_path / "a.log"), "r1", "abc").wait(30)
    assert out.read_text() == "abc"
    fast._spawn(cmd, str(tmp_path / "a.log"), "r2").wait(30)
    assert out.read_text() == "none"                              # never "no list"


def test_a_slots_gate_gets_the_list_too(tmp_path, monkeypatch, capsys):
    ran = []

    class Popen:
        def __init__(self, argv, **k):
            ran.append(" ".join(argv))

        def wait(self):
            return 0
    monkeypatch.setattr(slots, "_docker", lambda *a, **k: SimpleNamespace(
        returncode=0, stdout=b"SLOT-CHECKOUT abc OK\n"))
    monkeypatch.setattr(slots, "copy_back", lambda *a, **k: [])
    monkeypatch.setattr(slots.subprocess, "Popen", Popen)
    monkeypatch.setattr(slots, "GateMark", lambda *a: SimpleNamespace(
        start=lambda: SimpleNamespace(stop=lambda: None)))
    argv = ["run", "--container", "studio-slot", "--slot-repo", "/r", "--worktree",
            str(tmp_path), "--task", "T1", "--head", "a" * 40, "--", "pipeline", "--repo", "x"]
    monkeypatch.delenv(GR.ENV, raising=False)
    slots.main(argv)
    assert GR.ENV not in ran[-1]                                  # by hand: as before
    monkeypatch.setenv(GR.ENV, "aa,bb")
    slots.main(argv)
    assert f"{GR.ENV}=aa,bb" in ran[-1]
    assert "aa,bb" not in capsys.readouterr().out                 # the log keeps the command


def test_two_files_that_claim_one_run_both_count_for_nothing(repo, store):
    ours = result("a" * 40)
    put(repo, "a.sprint.json", ours)
    put(repo, "b.sprint.json", {**ours, "checks": []})
    store.event("game", "T1", "fast_lane_gate_started", detail={"run_id": "T1-sprint-1", "head": "a" * 40})
    assert GR.allowed(store, proj(repo), "T1") == "none"


# ------------------------------------------------- the run that has just ended
def ran(tmp_path, text, **kw):
    log = tmp_path / "run.log"
    log.write_text(text, encoding="utf-8")
    return {"run_id": "r1", "log": str(log), "signed": True, **kw}


def test_a_result_counts_as_its_runs_own_output_printed_it(tmp_path):
    v, forged = result("a" * 40), {**result("a" * 40), "result": "FAIL"}
    said = f"boot\n{GR.line('r1', forged)}\n{GR.line('r2', forged)}\n{GR.line('r1', v)}\n"
    run = ran(tmp_path, said)
    assert GR.vouched(run, v) and GR.vouched(run, {**v, "review_sheet": "x"})
    assert not GR.vouched(run, forged)                         # a line a game script printed before
    assert not GR.vouched(ran(tmp_path, "it ended early"), v, ended=True)
    assert not GR.vouched({**run, "log": str(tmp_path / "gone")}, v, ended=True)
    # a run of an older coordinator, and a slot's older copy of Foundry
    assert GR.vouched({"run_id": "r1"}, v)
    old = ran(tmp_path, "no line", slot="s1")
    assert GR.vouched(old, v, ended=True) and not GR.vouched(old, v)
    assert not GR.vouched(ran(tmp_path, said, slot="s1"), forged, ended=True)


def test_the_runner_prints_what_it_wrote(repo, tmp_path, fakes):
    from tests.coordinator.test_studio_gate import gate_file, regression_rules
    fakes[0](*regression_rules())
    out = []
    G.main(["--repo", str(repo), "--run-id", "r1", "--timeout", "20", "regression", "--selection", "ui",
            "--sprint", "P1"], out=out.append)
    v = json.loads(gate_file(repo, "P1", "latest/regression.json").read_text(encoding="utf-8"))
    assert GR.vouched(ran(tmp_path, "\n".join(out)), v), out[-3:]
    assert not GR.vouched(ran(tmp_path, "\n".join(out)), {**v, "result": "PASS", "checks": []})
