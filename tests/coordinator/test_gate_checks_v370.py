"""v0.181.370: a Studio gate passes only when every step ran, Studio had this commit's code, and
the failures it excuses are the ones that were there before."""
import json
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from foundry_coordinator import studio_calls as SC
from foundry_coordinator.adapters.base import FAIL, PASS
from foundry_coordinator.projects.roblox import studio_gate as G
from foundry_coordinator.projects.roblox.adapter import RobloxGameAdapter
from tests.coordinator.test_studio_gate import (  # noqa: F401  (fixtures)
    _rc, commit, fakes, gate_file, regression_rules, repo, run_regression)
from tests.coordinator.test_studio_gate_calls import host_half, lock_dir  # noqa: F401
from tests.win_ps import SHELLS

PWSH = next((x for x in SHELLS if "pwsh" in Path(x).name.lower()), "")       # the kit's gate wants 7
KIT = Path(__file__).resolve().parents[2] / "kits" / "roblox" / "template"


def verdicts(repo, sprint):
    return repo / "docs" / "progress" / f"{sprint}_gate_verdicts.json"


# ---------------------------------------------------------------- the host half ran to its end
@pytest.mark.parametrize("step", G.HOST_STEPS)
def test_a_host_half_without_one_of_its_steps_is_not_a_pass(repo, step):
    head = host_half(repo, "H1")
    assert G.calls_preconditions(str(repo), "H1", head)[0] is None
    v = json.loads(verdicts(repo, "H1").read_text(encoding="utf-8"))
    v.pop(step)
    verdicts(repo, "H1").write_text(json.dumps(v), encoding="utf-8")
    problem, files = G.calls_preconditions(str(repo), "H1", head)
    assert problem.startswith(G.HOST_UNFINISHED) and step in problem and files == {}


def test_tier_c_needs_the_no_code_step_too(repo):
    head = host_half(repo, "H2")
    v = json.loads(verdicts(repo, "H2").read_text(encoding="utf-8"))
    verdicts(repo, "H2").write_text(json.dumps({**v, "tier": "C"}), encoding="utf-8")
    assert "no code" in G.calls_preconditions(str(repo), "H2", head)[0]
    verdicts(repo, "H2").write_text(json.dumps({**v, "tier": "C", "no code": True}), encoding="utf-8")
    assert G.calls_preconditions(str(repo), "H2", head)[0] is None


@pytest.mark.parametrize("rc,whole", [(124, False), (124, True), (1, False), (3, True)])
def test_a_host_half_that_was_stopped_never_reaches_studio(repo, rc, whole):
    """Every step it wrote is true: the file is written after each step."""
    ran = []

    def run(cmd, cwd, timeout, env=None):
        if cmd[0] == "git":
            r = subprocess.run(cmd, capture_output=True, text=True)
            return r.returncode, r.stdout
        ran.append("finish" if "-Finish" in cmd else "calls" if "calls" in cmd else "host")
        host_half(repo, "H3")
        if not whole:
            v = json.loads(verdicts(repo, "H3").read_text(encoding="utf-8"))
            for k in ("lune", "lune negative control", "NEXT"):
                v.pop(k)
            verdicts(repo, "H3").write_text(json.dumps(v), encoding="utf-8")
        return rc, "stopped"
    a = SimpleNamespace(repo=str(repo), sprint="H3", run_id="r1", files="", suites="S45",
                        regression="none", tier="A", rerun="failed", host_timeout_min=1,
                        call_timeout=10, budget_min=1, group_min=1, runner="x")
    st = SC.run_pipeline(a, run=run, log=lambda *_: None)
    assert ran == ["host"] and st["result"] == "ERROR" and st["stage"] == "host"


@pytest.mark.skipif(not PWSH, reason="no PowerShell 7 on Windows")
@pytest.mark.parametrize("gone", [None, "lune", "NEXT"])
def test_the_kits_own_finish_wants_every_step(tmp_path, gone):
    root = tmp_path / "game"
    (root / "tools").mkdir(parents=True)
    (root / "docs" / "progress").mkdir(parents=True)
    for n in ("gate.ps1",):
        shutil.copy(KIT / "tools" / n, root / "tools" / n)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    commit(root, "init")
    head = host_half(root, "K1")
    v = json.loads(verdicts(root, "K1").read_text(encoding="utf-8"))
    if gone:
        v.pop(gone)
        verdicts(root, "K1").write_text(json.dumps(v), encoding="utf-8")
    (root / "docs" / "progress" / "K1_studio_lines.txt").write_text(
        "PASS: BOOT counts == EXPECTED_BOOT, 0 errors (server)\n"
        "PASS: BOOT counts == EXPECTED_BOOT, 0 errors (client)\n"
        "SUITE S1 pass=1 fail=0 expect=1 VERDICT PASS\n", encoding="utf-8")
    p = subprocess.run([PWSH, "-NoProfile", "-File", "tools/gate.ps1", "-Sprint", "K1",
                        "-Files", "src/a.lua", "-Tier", "A", "-Finish", "-StudioFile", "docs/progress/K1_studio_lines.txt"],
                       cwd=root, capture_output=True, text=True, timeout=120)
    out = p.stdout + p.stderr
    assert ("GATE K1 PASS" in out) is (gone is None), out
    if gone:                                  # the reasons go to the evidence log
        raw = (root / "docs" / "progress" / "K1_EVIDENCE_RAW.log").read_text(encoding="utf-8")
        assert f"GATE {gone} - the host steps did not finish" in raw, raw
    assert head


@pytest.mark.skipif(not PWSH, reason="no PowerShell 7 on Windows")
def test_the_kits_finish_refuses_another_tier_than_the_host_steps_ran_with(tmp_path):
    root = tmp_path / "game"
    (root / "tools").mkdir(parents=True)
    (root / "docs" / "progress").mkdir(parents=True)
    shutil.copy(KIT / "tools" / "gate.ps1", root / "tools" / "gate.ps1")
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    commit(root, "init")
    host_half(root, "K2")
    p = subprocess.run([PWSH, "-NoProfile", "-File", "tools/gate.ps1", "-Sprint", "K2",
                        "-Files", "src/a.lua", "-Tier", "C", "-Finish"], cwd=root, capture_output=True, text=True, timeout=120)
    out = p.stdout + p.stderr
    raw = (root / "docs" / "progress" / "K2_EVIDENCE_RAW.log").read_text(encoding="utf-8")
    assert "GATE K2 FAIL" in out and "ran as tier A, -Finish says C" in raw, out + raw


LUNE_STUB = {"spec that prints the line": ("LUNE 9/9 PASS", "LUNE 2/3 FAIL (1 ms)", 1, False),
             "failed after its line": ("", "LUNE 3/3 PASS (1 ms)", 1, False),
             "passed": ("", "LUNE 3/3 PASS (1 ms)", 0, True)}


@pytest.mark.skipif(not PWSH, reason="no PowerShell 7 on Windows")
@pytest.mark.parametrize("case", list(LUNE_STUB))
def test_the_kits_lune_step_goes_by_the_runners_last_line_and_exit_code(tmp_path, case):
    first, last, rc, ok = LUNE_STUB[case]
    text = (KIT / "tools" / "gate.ps1").read_text(encoding="utf-8")
    a = text.index("    # Wait for one lune run")
    b = text.index("    Invoke-GateStep 'lune negative control' {")
    (tmp_path / "out.txt").write_text(f"{first}\n{last}\n", encoding="utf-8")
    (tmp_path / "t.ps1").write_text(
        "$script:skipLune = @(); $luneCmd = 'x'; $script:luneRuns = @{}\n"
        f"$p = Start-Process pwsh -ArgumentList '-NoProfile','-Command','exit {rc}' -PassThru -NoNewWindow\n"
        "[void]$p.Handle\n"
        f"$script:luneRuns['specs'] = @{{ proc = $p; log = 'l'; out = '{tmp_path / 'out.txt'}'; err = 'none' }}\n"
        "function Invoke-GateStep($n, $b) { & $b }\n" + text[a:b], encoding="utf-8")
    p = subprocess.run([PWSH, "-NoProfile", "-File", str(tmp_path / "t.ps1")],
                       capture_output=True, text=True, timeout=120)
    assert ("PASS: GATE lune" in p.stdout) is ok and ("FAIL: GATE lune" in p.stdout) is not ok, \
        p.stdout + p.stderr


def test_a_spec_run_that_printed_pass_and_then_failed_is_not_a_pass():
    def got(text, rc):
        r = RobloxGameAdapter._lune_result("lune", r"^LUNE \d+/\d+ PASS", text, rc, "x.log", "h", 0)
        return r.result, r.detail
    assert got("LUNE 3/3 PASS", 0)[0] == PASS
    status, why = got("LUNE 3/3 PASS\nstack overflow", 1)
    assert status == FAIL and "exit code 1" in why
    assert got("LUNE 3/3 PASS", None)[0] == FAIL
    assert got("LUNE 2/3 FAIL", 0)[0] == FAIL


# ---------------------------------------------------------------- Studio holds this commit
def head_of(repo):
    return subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True,
                          text=True).stdout.strip()


@pytest.fixture
def game(repo, monkeypatch):
    """The repo with two scripts of the game, one of them not in Studio's project. Rng.lua has an
    older commit: a Studio that is behind holds that one (FAKE_STUDIO_STALE)."""
    (repo / "src" / "shared").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "shared" / "Rng.lua").write_text("return 0", encoding="utf-8")
    commit(repo, "older Rng")
    for p, text in (("src/shared/Rng.lua", "return 1"), ("src/server/Waves.server.lua", "return 2"),
                    ("tests/lib/Util.lua", "return 3"), ("tests/lune/spec.luau", "return 4")):
        (repo / p).parent.mkdir(parents=True, exist_ok=True)
        (repo / p).write_text(text, encoding="utf-8")
    (repo / "default.project.json").write_text(json.dumps({"name": "Game", "tree": {
        "ReplicatedStorage": {"Shared": {"$path": "src/shared"}, "TestLib": {"$path": "tests/lib"},
                              "First": {"$path": {"optional": "src/first"}}},
        "ServerScriptService": {"Server": {"$path": "src/server"}}}}), encoding="utf-8")
    commit(repo, "game")
    return repo


def gate_of(repo, sprint="V1", mode="calls", sync="rojo"):
    g = G.Gate(str(repo), sprint, mode, call_timeout=10)
    g.head, g.sync = head_of(repo), sync
    return g


def test_every_script_of_the_game_is_compared_by_the_runner_itself(fakes, game, monkeypatch):
    _, calls = fakes
    g = gate_of(game)
    try:
        c = g.verify_all("host.live_hash_all")
        assert c["result"] == "PASS" and "matched=4 differ=0 missing=0" in c["detail"], c
        assert not any("verifyLive" in x["args"].get("code", "") for x in calls())
        # nothing the sprint's own folder holds decides it
        G.write_json(os.path.join(g.gate_dir, "gate_expect_full.json"), {"rev": g.head, "files": {}})
        g.close()
        monkeypatch.setenv("FAKE_STUDIO_STALE", "Rng")      # read when the fake Studio starts
        g = gate_of(game)
        c = g.verify_all("host.live_hash_all")
        assert c["result"] == "FAIL" and c["required"] and "MISMATCH src/shared/Rng.lua" in c["detail"]
        # one the push left alone for the owner is named, and other work goes on
        g.hand_edits = ["src/shared/Rng.lua"]
        c = g.verify_all("host.live_hash_all")
        assert c["result"] == "PASS" and "left to the owner: src/shared/Rng.lua" in c["detail"]
    finally:
        g.close()


@pytest.mark.parametrize("strict,result", [(True, "FAIL"), (False, "PASS")])
def test_a_script_studio_does_not_have_fails_a_game_held_to_its_test_place(fakes, game, monkeypatch,
                                                                          strict, result):
    monkeypatch.setattr(G, "PLACE_TEST_ONLY", strict)
    head = head_of(game)
    os.remove(game / "src" / "shared" / "Rng.lua")               # Studio (the fake) has the tree
    g = gate_of(game)
    try:
        c = g.verify_all("host.live_hash_all")
        assert c["result"] == result and "src/shared/Rng.lua" in c["detail"] and g.head == head
        assert "UNRESOLVED src/shared/Rng.lua live=missing" in g.last_verify_all
    finally:
        g.close()


def test_what_cannot_be_read_is_never_a_pass(fakes, game, monkeypatch):
    set_rules, _ = fakes
    g = gate_of(game)
    try:
        for text in ("Studio is busy", '{"live": []}', '{"live": "x"}'):
            set_rules([{"tool": "execute_luau", "match": "local got = ", "text": text}])
            assert g.verify_all("x")["result"] == "UNKNOWN", text
        g.head, g._map = "f" * 40, None
        c = g.verify_all("x")
        assert c["result"] == "UNKNOWN" and c["required"]
    finally:
        g.close()


def test_what_is_not_compared_is_named(fakes, game):
    (game / "src" / "tools.lua").write_text("return 0", encoding="utf-8")
    (game / "src" / "first").mkdir()
    (game / "src" / "first" / "Load.client.lua").write_text("return 0", encoding="utf-8")
    commit(game, "more")
    g = gate_of(game, sync="mcp_push")
    try:
        c = g.verify_all("x")
        assert c["result"] == "PASS" and "mounted nowhere, so not in the game: src/first/Load.client.lua, " \
                                         "src/tools.lua" in c["detail"], c
        g.sync = "rojo"                                          # Rojo serves an optional mount
        assert "src/first" not in g.verify_all("x")["detail"]
    finally:
        g.close()


def run_sprint(repo, monkeypatch, sprint="UI-T0", files="src/server/Waves.server.lua"):
    from tests.coordinator.test_studio_gate import fake_host
    (repo / "docs" / "progress" / f"{sprint}_gate.json").write_text(json.dumps(
        {"schema": 1, "files": files.split(","), "selection": "ui", "stories": []}), encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "docs"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", "commit",
                    "-qm", "plan"], check=True)
    monkeypatch.setattr(G.shutil, "which", lambda n: n)
    out = []
    rc = G.main(["--repo", str(repo), "sprint", "--sprint", sprint, "--files", files], out=out.append,
                run_cmd=fake_host(repo, {f: "1dd2c64f" for f in files.split(",")}))
    return rc, out, json.loads(gate_file(repo, sprint, "latest/sprint.json").read_text(encoding="utf-8"))


VERIFIED = {"tool": "execute_luau", "match": "verifyLive",
            "text": "VERIFY matched=1/1 mismatched=0 unresolved=0 skipped=0"}


def test_a_stale_shared_module_stops_the_fast_lane_before_anything_runs(fakes, game, monkeypatch):
    set_rules, calls = fakes
    off, comm = regression_rules(extra_off=[VERIFIED])
    set_rules(off, comm)
    monkeypatch.setenv("FAKE_STUDIO_STALE", "Rng")
    rc, out, v = run_sprint(game, monkeypatch)
    assert rc == 2 and v["result"] == "ERROR", out
    assert "src/shared/Rng.lua" in v["error"] and G.STALE_WHY["rojo"] in v["error"]
    assert not [c for c in calls() if c["tool"] == "solo_playtest" or ".run(" in c["args"].get("code", "")]
    # what it stored is not carried, and a red result of an older runner on such a Studio is not either
    assert G.on_head(v) is False


def test_a_file_nobody_committed_is_told_to_the_session(fakes, game, monkeypatch):
    """Rojo serves the working tree: no sync brings Studio back to HEAD."""
    set_rules, _ = fakes
    off, comm = regression_rules(extra_off=[VERIFIED])
    set_rules(off, comm)
    (game / "src" / "shared" / "Rng.lua").write_text("return 'later'", encoding="utf-8")
    rc, _, v = run_sprint(game, monkeypatch)
    assert rc == 2 and G.UNCOMMITTED in v["error"] and "src/shared/Rng.lua" in v["error"]
    assert "not yours" in v["error"] and any(m in v["error"] for m in SC.OWN_FILE_MARKERS)


def test_a_baseline_is_taken_on_its_commit_only(fakes, game, monkeypatch):
    set_rules, calls = fakes
    set_rules(*regression_rules())
    monkeypatch.setenv("FAKE_STUDIO_STALE", "Rng")
    out = []
    rc = G.main(["--repo", str(game), "baseline", "--sprint", "B1", "--selection", "ui"], out=out.append)
    assert rc == 2 and any("src/shared/Rng.lua" in x for x in out), out
    assert not [c for c in calls() if ".run(" in c["args"].get("code", "")]
    assert G.load_baseline(str(gate_file(game, "B1", "baseline.json").parent), "B1") is None
    monkeypatch.delenv("FAKE_STUDIO_STALE")
    G.main(["--repo", str(game), "baseline", "--sprint", "B2", "--selection", "ui"], out=out.append)
    assert G.load_baseline(str(gate_file(game, "B2", "baseline.json").parent), "B2")


@pytest.mark.parametrize("cid,result,counts", [
    ("host.live_hash", "FAIL", False), ("host.live_hash_all", "UNKNOWN", False),
    ("calls.verify_post", "FAIL", False), ("host.live_hash", "PASS", True), ("story.x", "FAIL", True)])
def test_a_stored_result_of_a_studio_that_was_not_at_head_counts_for_nothing(cid, result, counts):
    assert G.on_head({"checks": [_rc(cid, result, "")]}) is counts


def test_the_files_a_hand_edit_may_not_touch(game, monkeypatch):
    g = gate_of(game, sync="mcp_push")
    try:
        monkeypatch.setattr(G, "suite_inputs", lambda *a: ({"S28": ["src/server/Waves.server.lua"]},))
        assert g.uses([]) == set()
        assert g.uses(["S28"]) == {"src/server/Waves.server.lua", "tests/RegressionIndex.lua",
                                   "tests/lib/StoryHarness.lua", "tests/lib/Util.lua"}
        assert "src/shared/Rng.lua" in g.uses([], play=True)        # stories judge the game itself
    finally:
        g.close()


# ---------------------------------------------------------------- the same failure as before
def _suite(fails, **kw):
    return {**_rc("regression.S45", "FAIL", "SUITE S45 pass=9 fail=1 expect=10 VERDICT FAIL"),
            "fails": fails, **kw}


def test_another_failing_test_with_the_same_count_stays_required():
    base = {"head": "b" * 40, "checks": [_suite(["old test"])]}
    now = [_suite(["a different test"]), _rc("regression.verdict", "FAIL", "GATE regression FAIL")]
    assert G.apply_baseline(now, base)["new_or_worse"] == ["regression.S45"]
    assert G.overall(now) == "FAIL"
    # a real run has its other checks (overall() fails a run with no required check at all)
    now = [_rc("host.clean_tree", "PASS", ""), _suite(["old test"]),
           _rc("regression.verdict", "FAIL", "GATE regression FAIL")]
    assert G.apply_baseline(now, base)["pre_existing"] == ["regression.S45"]
    assert G.overall(now) == "PASS"


def test_a_call_that_timed_out_excuses_only_its_own_step():
    row = {**_rc("regression.call7", "UNKNOWN", "CALL 7: timed out after 90 s"), "of": "S45#1"}
    base = {"head": "b" * 40, "checks": [row]}
    other = {**row, "id": "regression.call9", "detail": "CALL 9: timed out after 90 s", "of": "S46#2"}
    same = {**row, "id": "regression.call8", "detail": "CALL 8: timed out after 90 s", "required": True}
    got = G.apply_baseline([other, same], base)
    assert got["new_or_worse"] == ["regression.call9"] and got["pre_existing"] == ["regression.call8"]


def test_the_runner_writes_down_which_assertions_failed(fakes, repo):
    set_rules, _ = fakes
    off, comm = regression_rules(extra_comm=[{"tool": "eval_client_runtime", "match": "clientFog",
                                              "text": "PASS: one\nFAIL: fog missing after 3.2 s"}])
    set_rules(off, comm)
    _, out, v = run_regression(repo, "N1")
    row = next(c for c in v["checks"] if c["id"] == "regression.S46")
    assert row["result"] == "FAIL" and row["fails"] == ["fog missing after # s"], out


def test_a_number_that_names_something_is_kept():
    lines = G.fail_lines("FAIL: slot 3 is empty\nFAIL: slot 4 is empty\nFAIL: Button12 took 31 ms\n"
                         "FAIL: got 17, want 20\nFAIL: unit 1048576 at -3.25, 0.5\nFAIL: S28 wave 2")
    assert lines == ["Button12 took # ms", "S28 wave 2", "got #, want 20", "slot 3 is empty",
                     "slot 4 is empty", "unit # at #, #"]


def test_a_red_suite_that_names_no_failure_is_not_excused_by_one_that_does():
    base = {"head": "b" * 40, "checks": [_suite(["old test"])]}
    now = [{k: v for k, v in _suite([]).items() if k != "fails"}]
    assert G.apply_baseline(now, base)["new_or_worse"] == ["regression.S45"]
    assert G.apply_baseline([_suite([])], base)["new_or_worse"] == ["regression.S45"]


def test_two_calls_without_a_suite_are_told_apart_by_their_number():
    row = {**_rc("regression.call7", "UNKNOWN", "CALL 7: timed out after 90 s"), "of": "S45#1"}
    loose = _rc("regression.call2", "UNKNOWN", "CALL 2: timed out after 90 s")
    base = {"head": "b" * 40, "checks": [row, loose]}
    got = G.apply_baseline([dict(loose), _rc("regression.call3", "UNKNOWN", "CALL 3: timed out after 90 s")],
                           base)
    assert got == {"head": "b" * 40, "pre_existing": ["regression.call2"], "new_or_worse": ["regression.call3"]}


@pytest.mark.parametrize("rc,text,ok", [
    (0, "LUNE 3/3 PASS (9 ms)", True), (1, "LUNE 3/3 PASS (9 ms)", False),
    (0, "LUNE 9/9 PASS\nLUNE 2/3 FAIL (9 ms)", False), (0, "nothing", False)])
def test_the_runners_own_last_line_and_exit_code_decide(rc, text, ok):
    assert G.lune_passed(rc, text, r"LUNE \d+/\d+ (PASS|FAIL)")[0] is ok
    r = RobloxGameAdapter._lune_result("lune", r"^LUNE \d+/\d+ PASS[^\r\n]*", text, rc, "x.log", "h", 0)
    assert (r.result == PASS) is ok


# ---------------------------------------------------------------- what a session may ask for
def _calls(own, tier, changed=None):
    def changed_files(base, head):
        if changed == "broken":
            raise RuntimeError("git")
        return own if changed is None else changed
    sc = SC.StudioCalls.__new__(SC.StudioCalls)
    sc._files = lambda P, t, head: list(own)
    sc._tier = lambda P, tid: tier
    P = SimpleNamespace(ws=SimpleNamespace(changed_files=changed_files))
    return lambda files, asked, track=False, base="b" * 40: sc._asked(
        P, {"task_id": "T1", "base_sha": base}, "h" * 40, files, asked, track)


def test_a_sessions_short_file_list_and_low_tier_only_add():
    ask = _calls(["src/shared/Rng.lua", "tests/S1.lua"], "B")
    files, tier = ask(["tests/S1.lua"], "C")
    assert "src/shared/Rng.lua" in files and tier == "B"
    # the sprint's own files first, then what the session added (the gate's -Files order)
    assert ask(["src/x.lua"], "A") == (["src/shared/Rng.lua", "tests/S1.lua", "src/x.lua"], "A")
    assert _calls(["src/shared/Rng.lua"], "C")([], "C")[1] == "A"          # code changed: never C
    assert _calls(list(SC.DEFAULT_FILES), "C", ["docs/a.md"])([], "C")[1] == "C"          # none did
    # code outside the sprint's scope, or a change git cannot tell: never C
    assert _calls(list(SC.DEFAULT_FILES), "C", ["docs/a.md", "src/other/X.lua"])([], "C")[1] == "A"
    assert _calls(list(SC.DEFAULT_FILES), "C", "broken")([], "C")[1] == "A"
    assert _calls(list(SC.DEFAULT_FILES), "C", [])([], "C", base="")[1] == "A"
    assert ask(["tests/S1.lua"], "C", True) == (["tests/S1.lua"], "C")     # a track's own batch
