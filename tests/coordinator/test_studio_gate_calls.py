"""studio_gate `calls` mode (2026-10-27, reports/STUDIO_GATE_SCRIPTED_PLAN.md): the session
gate's Studio half as a script, with the fake MCP servers of test_studio_gate.py (never
Studio). The fake Studio plans exactly what GateRunner.run would for the explicit id list
(plan_for) and tallies with the pure-Python GateRunner.tally mirror."""

import json
import os
import re
import subprocess

import pytest

from foundry_coordinator import live_tests
from foundry_coordinator.projects.animaluprising import studio_gate as G
from tests.coordinator.test_studio_gate import (  # noqa: F401  (fixtures)
    BOOT_C, BOOT_S, ENV_BRIDGE, INDEX, OFFICIAL_OBJ, PLAYER, VERIFY_OK, commit, fakes, gate_file,
    repo)

UI = ["S28", "S46", "S49", "S45", "S04"]


@pytest.fixture(autouse=True)
def lock_dir(tmp_path, monkeypatch):
    """AU's studio.lock lives in a temp folder in every test (never C:/Roblox/_scratch)."""
    d = tmp_path / "locks"
    d.mkdir()
    monkeypatch.setenv("AU_LOCK_DIR", str(d))
    return d


def plan_for(index_text: str, ids: list) -> str:
    """What GateRunner.run(<ids>) prints (buildPlan + emitCall)."""
    idx = G.parse_regression_index(index_text)
    by = {e["id"]: e for e in idx["entries"]}
    out = [f"REGRESSION PLAN {'+'.join(ids)} - {len(ids)} suite(s)",
           f"CALL 1 [vm=server] robloxstudio-mcp eval_server_runtime :: {BOOT_S}",
           f"CALL 2 [vm=client] robloxstudio-mcp eval_client_runtime :: {BOOT_C}"]
    n = 2
    for i in ids:
        e = by[i]
        for si, step in enumerate(e["steps"], 1):
            n += 1
            vm = G.step_vm(step, e)
            if vm == "offstudio":
                out.append(f"CALL {n} [vm=host] SKIP (offstudio - run x) :: recorded as SKIP, never as PASS")
                continue
            if e.get("loader") == "bridge" or step == "main":
                out.append(f"CALL {n} [vm={vm}] MANUAL (bridge) :: run tests/{e['file']}.lua per its "
                           f"header runbook in a fresh {vm.upper()} VM")
                continue
            if si in (e.get("tightBefore") or []):
                out.append(f"NOTE {i}: CALL {n} must be issued back-to-back with CALL {n - 1} in ONE "
                           f"tool response (client timing window)")
            if re.search(r"<[\w]+>", step):
                out.append(f"NOTE {i}: CALL {n} is DYNARG - paste the <token> value")
            tool = {"server": "robloxstudio-mcp eval_server_runtime",
                    "client": "robloxstudio-mcp eval_client_runtime",
                    "edit": "Roblox_Studio execute_luau (datamodel Edit)"}[vm]
            out.append(f"CALL {n} [vm={vm}] {tool} :: {G.step_payload(e, step)[1]}")
    # GateRunner.run always ends its plan with this NOTE (a cut-off reply lacks it)
    out.append("NOTE when all CALLs are done: run GateRunner.tally(...)")
    return "\n".join(out)


def mirror_for(index_text: str, ids: list) -> dict:
    idx = G.parse_regression_index(index_text)
    by = {e["id"]: e for e in idx["entries"]}
    suites, n = [], 2
    for i in ids:
        e = by[i]
        calls = list(range(n + 1, n + 1 + len(e["steps"])))
        n += len(e["steps"])
        suites.append({"id": i, "calls": calls, "expect": e.get("expectPass"),
                       "designedFails": e.get("designedFails", 0),
                       "offstudio": e.get("vm") == "offstudio"})
    return {"label": "+".join(ids), "boot": [1, 2], "suites": suites}


def rules(ids, index=INDEX, extra_off=(), extra_comm=(), verify=VERIFY_OK):
    official = list(extra_off) + [
        verify,
        {"tool": "execute_luau", "match": r"\.run\(", "text": plan_for(index, ids)},
        {"tool": "execute_luau", "match": r"\.tally\(", "mirror": mirror_for(index, ids)},
        {"tool": "execute_luau", "match": "S.src", "text": OFFICIAL_OBJ},
        {"tool": "get_console_output", "text": ""}]
    community = list(extra_comm) + [
        PLAYER,
        {"tool": "eval_server_runtime", "match": "boot\\(\\)",
         "text": "BOOT(server) loaded=36 errors=0\nPASS: BOOT counts == EXPECTED_BOOT, 0 errors (server - 36 loaded)"},
        {"tool": "eval_client_runtime", "match": "boot\\(\\)",
         "text": "BOOT(client) loaded=13 errors=0\nPASS: BOOT counts == EXPECTED_BOOT, 0 errors (client - 13 loaded)"},
        {"tool": "eval_server_runtime", "match": "setupServer", "text": "PASS: s1\nINFO unitId=99"},
        {"tool": "eval_client_runtime", "match": "clientFog", "text": "PASS: fog"},
        {"tool": "eval_server_runtime", "match": "S.prep", "text": "PASS: prep"},
        {"tool": "eval_server_runtime", "match": "S.seed",
         "text": json.dumps({"ok": True, "bridge": "ok", "result": json.dumps(
             ["PASS: seed", json.dumps({"unitId": 77})]), "output": []})},
        {"tool": "eval_client_runtime", "match": "clientCorrections1", "text": "PASS: corr"},
        {"tool": "execute_luau", "match": "__GateBridge_", "text": ENV_BRIDGE},
    ]
    return official, community


def host_half(repo, sprint, ok=True, head=None):
    """What gate.ps1's host half leaves behind: the HEAD-stamped verdicts + the file map."""
    head = head or subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True,
                                  text=True).stdout.strip()
    d = repo / "docs" / "progress"
    (d / f"{sprint}_gate_verdicts.json").write_text(json.dumps({
        "headSha": head, "sprint": sprint, "tier": "A", "HEAD": True, "clean tree": True,
        "index suites": True, "crlf": True, "hash expect": True, "lune": ok,
        "lune negative control": True, "NEXT": True}), encoding="utf-8")
    (d / f"{sprint}_gate_expect.json").write_text(json.dumps({
        "rev": head, "files": {"tests/S28_check.lua": "1dd2c64f"}}), encoding="utf-8")
    return head


def run_calls(repo, sprint, *extra, out=None, **inject):
    out = [] if out is None else out
    rc = G.main(["--repo", str(repo), "--timeout", "20", "--run-id", f"rid-{sprint}", "calls",
                 "--sprint", sprint, *extra], out=out.append, **inject)
    return rc, out


def lines_of(repo, sprint):
    return (repo / "docs" / "progress" / f"{sprint}_studio_lines.txt").read_text(encoding="ascii")


def finish_would_pass(text: str) -> bool:
    """tools/gate.ps1 -Finish's Studio-file rules (tier A), ported line for line."""
    ls = text.splitlines()
    studio_fail = sum(1 for x in ls if re.match(r"^FAIL: GATE[\[\] ]", x))
    suites = sum(1 for x in ls if x.startswith("SUITE ") or re.match(r"^(PASS|FAIL|SKIP): GATE suite ", x))
    regs = sum(1 for x in ls if x.startswith("GATE regression "))
    boot_pass = sum(1 for x in ls if x.startswith("PASS: BOOT counts"))
    boot_fail = sum(1 for x in ls if x.startswith("FAIL: GATE boot"))
    return studio_fail == 0 and boot_pass >= 2 and boot_fail == 0 and (suites + regs) > 0


def tool_calls(calls, tool):
    return [c for c in calls() if c["tool"] == tool]


# ---- pure parts --------------------------------------------------------------------
def test_select_gate_ports_gate_ps1_d3_subset_and_suites():
    idx = G.parse_regression_index(INDEX.replace(
        'id = "S60", file = "S60_check", vm = "server", steps = { "main" } }',
        'id = "S60", file = "S60_check", vm = "server", steps = { "main" }, expectPass = nil }'))
    full = G.select_gate(idx, "full")
    # D3: S60 (expectPass = nil) is out of full; S50 has no expectPass field at all
    assert [e["id"] for e in full["rows"]] == UI + ["S50"]
    assert any("S50 has no expectPass field" in p for p in full["problems"])
    sub = G.select_gate(idx, "subset:ui", "S49")
    assert [e["id"] for e in sub["rows"]] == UI                 # gate.ps1's NEXT order kept
    assert sub["suites"] == ["S49"] and not sub["problems"]
    own = G.select_gate(idx, "S45", "S28,S46")
    assert [e["id"] for e in own["rows"]] == ["S45", "S28", "S46"]   # own suites appended
    assert [e["id"] for e in G.select_gate(idx, "ui")["rows"]] == UI               # bare subset name
    assert G.select_gate(idx, "S45, S46")["regression"] == ["S45", "S46"]
    assert any("unknown subset 'nope'" in p for p in G.select_gate(idx, "subset:nope")["problems"])
    assert any("'S99' has no index row" in p for p in G.select_gate(idx, "S99")["problems"])
    assert any("S60 is selected but unpinned" in p for p in G.select_gate(idx, "S60")["problems"])
    assert any("-Suites X1 has no index row" in p for p in G.select_gate(idx, "none", "X1")["problems"])
    assert G.select_gate(idx, "none")["rows"] == []
    two = G.parse_regression_index(INDEX.replace('id = "S45", file', 'id = "S45", players = 2, file'))
    assert G.select_gate(two, "subset:ui")["manual"] == ["S45"]
    disp, last = G.display_numbers(G.select_gate(idx, "subset:ui")["rows"])
    assert last == 9 and disp[("S46", 2)] == 5 and disp[("S04", 1)] == 9


# v0.181.392: only the checkout AU_INDEX_REPO (or AU_REPO) names; with neither the test is
# skipped and no git runs at collection.
REAL_REPO = os.environ.get("AU_INDEX_REPO") or os.environ.get("AU_REPO") or ""
REAL_REV = "fec207b4"


def _real_index():
    if not REAL_REPO:
        return None
    try:
        p = subprocess.run(["git", "-C", REAL_REPO, "show", f"{REAL_REV}:tests/RegressionIndex.lua"],
                           capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return p.stdout.decode("utf-8") if p.returncode == 0 else None


@pytest.mark.skipif(_real_index() is None,
                    reason="no AU checkout at fec207b4 named by AU_INDEX_REPO or AU_REPO")
def test_real_index_full_is_69_rows_331_calls_like_gate_ps1():
    """gate.ps1's NEXT preview for GF-GATE1 full at fec207b4: 69 rows / 331 step CALLs
    (CALL 333 incl. boot); S17 (players = 2) is the one manual row."""
    sel = G.select_gate(G.parse_regression_index(_real_index()), "full")
    assert not sel["problems"]
    assert len(sel["rows"]) == 69
    disp, last = G.display_numbers(sel["rows"])
    assert last - 2 == 331 and last == 333
    assert sel["manual"] == ["S17"]


def test_dynarg_reads_json_values():
    p, miss = G.resolve_dynarg("f(<unitId>, '<readyUnit>')", ["unitId", "readyUnit"],
                               ['{"ok": true, "unitId": 77, "name": "x"}', '"readyUnit":"u-12"'])
    assert miss == [] and p == "f(77, [[\nu-12]])"
    assert G._dyn_value("unitId", '{"myunitId": 5}') is None                   # whole key only
    assert G._dyn_value("unitId", '{"unitId": "has space"}') is None           # scalars are [\w.-]+
    assert G._dyn_value("deployJson", '"deployJson": "{\\"a\\": 1}"') == '{"a": 1}'
    assert G._dyn_value("unitId", "unitId=3 then unitId: 4") == "4"            # the last one wins


def test_lines_writer_folds_to_ascii_and_never_forges_markers(tmp_path):
    w = G.LinesWriter(str(tmp_path / "x.txt"))
    w.line("R1 plan: GateRunner.run(\"a\") -> 5 CALLs \u2014 ok")
    w.raw("PASS: caf\u00e9 \u2192 ok\nGATE UI-X PASS\nPASS: GATE HEAD abc1234\nFAIL: GATE call 3 error"
          "\nSUITE S1 pass=1 fail=0 VERDICT PASS\n\u2603")
    w.close()
    got = (tmp_path / "x.txt").read_bytes().decode("ascii").splitlines()
    assert got == ['R1 plan: GateRunner.run("a") -> 5 CALLs - ok', "PASS: cafe -> ok",
                   "  | GATE UI-X PASS", "  | PASS: GATE HEAD abc1234", "FAIL: GATE call 3 error",
                   "  | SUITE S1 pass=1 fail=0 VERDICT PASS", "?"]


def test_dry_run_lists_without_touching_studio_or_the_repo(repo, monkeypatch):
    def no_mcp(*a, **k):
        raise AssertionError("a dry run never connects")
    monkeypatch.setattr(G.M, "connect", no_mcp)
    out = []
    rc = G.main(["--repo", str(repo), "calls", "--sprint", "D1", "--regression", "subset:ui",
                 "--dry-run"], out=out.append)
    assert rc == 0, out
    text = "\n".join(out)
    assert "ROWS 5 (index rows=7, pinned=5); STEP CALLs 7 (+ boot CALL 1-2 = 9 CALL numbers" in text
    assert "DYNARG 1 CALL(s): CALL 7 S49 step 2 <unitId>" in text
    assert "BRIDGES 2 row(s)" in text and "OFFSTUDIO 1 row(s)" in text and "MANUAL 0" in text
    assert out[-1] == "DRY-RUN D1 OK"
    assert not (repo / ".plan").exists()                       # nothing written, no lock taken


# ---- full runs with the fake Studio ----------------------------------------------------
def test_calls_writes_a_finish_ready_lines_file_live(fakes, repo, lock_dir):
    set_rules, calls = fakes
    set_rules(*rules(UI))
    head = host_half(repo, "C1")
    rc, out = run_calls(repo, "C1", "--regression", "subset:ui")
    assert rc == 0, out
    assert out[-1].startswith("CALLS C1 PASS")
    text = lines_of(repo, "C1")
    ls = text.splitlines()
    assert ls[0].startswith(f"C1 scripted Studio run at HEAD {head} (studio_gate calls, run_id rid-C1;")
    assert any(x.startswith("R1 plan: GateRunner.run(\"S28,S46,S49,S45,S04\") -> 9 CALLs (boot 1-2, "
                            "S28 3, S46 4-5, S49 6-7, S45 8, S04 9)") for x in ls)
    i_pre = next(i for i, x in enumerate(ls) if x.startswith("PRE-PLAY VERIFY"))
    i_post = next(i for i, x in enumerate(ls) if x.startswith("POST-PLAY VERIFY"))
    i_first_call = next(i for i, x in enumerate(ls) if x.startswith("CALL "))
    assert i_pre < i_first_call < i_post
    assert "VERIFY matched=1/1 mismatched=0 unresolved=0 skipped=0" in ls[i_pre + 1:i_first_call]
    for n in range(3, 10):
        assert any(x.startswith(f"CALL {n} [vm=") for x in ls), n
    assert any(x.startswith("CALL 7 [vm=client] eval_client_runtime DYNARG :: ") and
               "clientCorrections1(77)" in x for x in ls)                   # JSON DYNARG resolved
    assert "SUITE S46 pass=2 fail=0 expect=2 designedFails=0 VERDICT PASS" in ls
    assert text.isascii() and finish_would_pass(text)
    # the control center's tracker reads it as a Studio CALL file: CALL 9 of 9
    c = live_tests.read(str(repo / "docs" / "progress" / "C1_studio_lines.txt"))
    assert c.calls == 9 and c.call == 9 and c.failed == 0
    v = json.load(open(gate_file(repo, "C1", f"{head[:12]}.calls.json")))
    assert v["mode"] == "calls" and v["result"] == "PASS" and v["run_id"] == "rid-C1"
    assert v["counts"] == {"rows": 5, "fresh": 5, "carried": 0, "passed": 4, "failed": 0,
                           "unknown": 0, "manual": 0}
    assert v["rows"]["S46"]["calls"] == [4, 5] and v["lines_sha256"]
    assert "PASS: BOOT counts" in v["evidence"]["boot"] and "VERIFY matched=1/1" in v["evidence"]["verify_pre"]
    assert "SUITE S28" in v["evidence"]["tally"]
    summary = (gate_file(repo, "C1", "calls_summary.txt")).read_text(encoding="utf-8")
    assert summary.splitlines()[0].startswith("GATE C1 scripted Studio half PASS")
    assert len(summary.splitlines()) == 1                        # failures only: none
    assert json.load(open(gate_file(repo, "C1", "status.json")))["phase"] == "done"
    assert not (repo / ".plan" / "tmp" / "gate" / G.LOCK_NAME).exists()
    assert not (lock_dir / "studio.lock").exists()               # AU's studio.lock released
    run = next(c for c in calls() if ".run(" in c["args"].get("code", ""))
    assert "S28,S46,S49,S45,S04" in run["args"]["code"]          # the explicit ordered id list


def test_manual_rows_are_listed_skipped_and_never_red(fakes, repo, monkeypatch):
    """With the multiplayer lane switched off (FOUNDRY_GATE_MULTIPLAYER=0)."""
    monkeypatch.setattr(G, "RUN_MULTIPLAYER", False)
    set_rules, calls = fakes
    index = INDEX.replace('id = "S45", file', 'id = "S45", players = 2, file')
    (repo / "tests" / "RegressionIndex.lua").write_text(index, encoding="utf-8")
    commit(repo, "S45 needs two players")
    set_rules(*rules(["S28", "S46", "S49", "S04"], index=index))
    host_half(repo, "M1")
    rc, out = run_calls(repo, "M1", "--regression", "subset:ui")
    assert rc == 0, out
    text = lines_of(repo, "M1")
    assert "NOTE MANUAL S45 (players=2) CALL 8: needs a 2-player playtest (session runs it with " \
           "multiplayer_playtest)" in text
    assert "CALL 8 [vm=edit] MANUAL (players=2) :: S45 - needs a 2-player playtest" in text
    assert "SKIP: GATE suite S45 - MANUAL: needs a 2-player playtest" in text
    assert finish_would_pass(text)
    assert not any("S.src" in c["args"].get("code", "") for c in calls())       # never run
    v = json.load(open(gate_file(repo, "M1", "latest/calls.json")))
    assert v["result"] == "PASS" and v["counts"]["manual"] == 1
    assert v["manual"] == [{"row": "S45", "players": 2, "calls": [8], "why": G.MANUAL_WHY}]
    assert v["rows"]["S45"]["verdict"] == "MANUAL"
    assert "MANUAL S45 (CALL 8)" in "\n".join(v["summary"])


def test_two_player_rows_run_in_a_multiplayer_lane_and_count_as_fresh(fakes, repo):
    """2026-10-30 MV2-11: S17 (players = 2) was MANUAL, so its suite never got a fresh record
    and the sprint parked. Now the row runs after the solo rows in a multiplayer_playtest with
    that many clients, tallied on its own, and scores like any other row."""
    set_rules, calls = fakes
    index = INDEX.replace('id = "S46", file', 'id = "S46", players = 2, file')
    (repo / "tests" / "RegressionIndex.lua").write_text(index, encoding="utf-8")
    commit(repo, "S46 needs two players")
    solo = ["S28", "S49", "S45", "S04"]
    two = [{"tool": "eval_server_runtime", "match": "return #game", "text": "2"},
           # the fake matches against json.dumps(args): the long bracket's newline is "\\n"
           {"tool": "execute_luau", "match": r"\.run\(\[=*\[\\nS46\]", "text": plan_for(index, ["S46"])},
           {"tool": "execute_luau", "match": r"\.tally\(\[=*\[\\nS46\]",
            "mirror": mirror_for(index, ["S46"])}]
    off, comm = rules(solo, index=index, extra_off=two[1:], extra_comm=two[:1])
    set_rules(off, comm)
    head = host_half(repo, "MP1")
    rc, out = run_calls(repo, "MP1", "--regression", "subset:ui")
    assert rc == 0, out
    text = lines_of(repo, "MP1")
    assert "MULTIPLAYER lane: S46 in a 2-player playtest" in text
    assert "SKIP: GATE suite S46 - MANUAL" not in text
    assert "SUITE S46 pass=2 fail=0" in text and finish_would_pass(text)
    mp = [c["args"] for c in calls() if c["tool"] == "multiplayer_playtest"]
    assert mp and mp[0]["action"] == "start" and mp[0]["numPlayers"] == 2
    assert mp[-1]["action"] == "end"
    v = json.load(open(gate_file(repo, "MP1", f"{head[:12]}.calls.json")))
    assert v["rows"]["S46"]["verdict"] == "PASS" and v["rows"]["S46"]["fresh"] is True
    assert v["counts"]["manual"] == 0 and v["manual"] == []
    # the multiplayer lane's tally reaches the evidence block (suite:S46 record), not only
    # the solo lane's (2026-10-31 MV2-11: S17 never got a fresh record)
    assert "SUITE S46" in v["evidence"]["tally"] and "SUITE S28" in v["evidence"]["tally"]


def test_rerun_failed_carries_only_passed_untouched_regression_rows(fakes, repo):
    set_rules, calls = fakes
    off, comm = rules(UI, extra_comm=[{"tool": "eval_client_runtime", "match": "clientFog",
                                       "text": "FAIL: fog missing"}])
    set_rules(off, comm)
    h1 = host_half(repo, "R1")
    rc, out = run_calls(repo, "R1", "--regression", "subset:ui")
    assert rc == 1, out
    v1 = json.load(open(gate_file(repo, "R1", f"{h1[:12]}.calls.json")))
    assert [f["row"] for f in v1["failures"]] == ["S46"]
    assert v1["failures"][0]["fail_lines"] == ["FAIL: fog missing"]
    assert v1["failures"][0]["calls"] == [4, 5] and v1["failures"][0]["lines"]
    assert not finish_would_pass(lines_of(repo, "R1"))           # FAIL: GATE suite S46
    summary = gate_file(repo, "R1", "calls_summary.txt").read_text(encoding="utf-8")
    assert "FAIL S46 (CALL 4-5; docs/progress/R1_studio_lines.txt lines" in summary
    assert "S28" not in summary                                   # passing rows never listed
    # the fix lands (a docs-only commit here: no file a suite covers changes)
    (repo / "docs" / "notes.md").write_text("fixed\n", encoding="utf-8")
    commit(repo, "fix")
    set_rules(*rules(["S46", "S04"]))
    h2 = host_half(repo, "R1")
    n0 = len(calls())
    rc, out = run_calls(repo, "R1", "--suites", "S28", "--regression", "subset:ui", "--rerun", "failed")
    assert rc == 0, out
    text = lines_of(repo, "R1")
    # S49 and S45 passed at h1 and nothing they cover changed: carried. S28 is the sprint's
    # own suite: it passed at h1 and no src/ or tests/ file changed since, so it carries
    # too (2026-11-04 POL-1). S46 failed (never carried), S04 was a SKIP (not a PASS)
    assert "CALL 6 CARRIED from " + h1[:12] + " PASS (S49 step 1)" in text
    assert "CALL 8 CARRIED from " + h1[:12] + " PASS (S45 step 1)" in text
    assert "PASS: GATE suite S49 - CARRIED from " + h1[:12] in text
    assert "PASS: GATE suite S28 - CARRIED from " + h1[:12] in text
    assert "CALL 3 [vm=server] bridge" not in text and "CALL 9 [vm=host] SKIP" in text
    assert finish_would_pass(text)
    run = next(c for c in calls()[n0:] if ".run(" in c["args"].get("code", ""))
    assert "S46,S04" in run["args"]["code"] and "S28" not in run["args"]["code"]
    v2 = json.load(open(gate_file(repo, "R1", f"{h2[:12]}.calls.json")))
    assert v2["counts"]["carried"] == 3 and v2["rows"]["S49"]["carried_from"] == h1
    assert v2["rows"]["S28"]["carried_from"] == h1
    # --rerun all: nothing carries
    out = []
    G.main(["--repo", str(repo), "calls", "--sprint", "R1", "--regression", "subset:ui",
            "--rerun", "all", "--dry-run"], out=out.append)
    assert "CARRY 0 row(s) (--rerun all)" in "\n".join(out)
    out = []
    G.main(["--repo", str(repo), "calls", "--sprint", "R1", "--regression", "subset:ui",
            "--dry-run"], out=out.append)
    # everything passed at h2 (S45/S49 as carried checks): all four regression rows carry
    # (S04 was a SKIP)
    assert (f"CARRY 4 row(s): S28 from {h2[:12]}, S45 from {h2[:12]}, S46 from {h2[:12]}, "
            f"S49 from {h2[:12]}") in "\n".join(out)


def test_refuses_without_a_host_half_pass_at_head(fakes, repo, monkeypatch):
    set_rules, calls = fakes
    set_rules(*rules(UI))
    rc, out = run_calls(repo, "H1", "--regression", "subset:ui")
    assert rc == 2 and "C1" not in out[-1] and "missing or unreadable" in out[-1]
    host_half(repo, "H1", head="a" * 40)                          # stamped at another HEAD
    rc, out = run_calls(repo, "H1", "--regression", "subset:ui")
    assert rc == 2 and "the host half must pass at the current HEAD" in out[-1]
    host_half(repo, "H1", ok=False)                               # lune failed
    rc, out = run_calls(repo, "H1", "--regression", "subset:ui")
    assert rc == 2 and "did not pass" in out[-1] and "lune" in out[-1]
    assert calls() == []                                          # Studio never touched


def test_head_moved_during_the_run_is_a_tooling_error(fakes, repo):
    set_rules, calls = fakes
    set_rules(*rules(UI))
    host_half(repo, "HM")
    seen = []

    def run_cmd(argv, cwd, timeout):
        if argv == ["git", "rev-parse", "HEAD"]:
            seen.append(1)
            if len(seen) > 1:
                return 0, "b" * 40
        return G.default_run_cmd(argv, cwd, timeout)
    rc, out = run_calls(repo, "HM", "--regression", "subset:ui", run_cmd=run_cmd)
    assert rc == 2, out
    assert any("HEAD moved during the run" in o for o in out)
    assert "FAIL: GATE HEAD moved during the run" in lines_of(repo, "HM")
    assert json.load(open(gate_file(repo, "HM", "latest/calls.json")))["result"] == "ERROR"


def test_a_docs_only_commit_during_the_run_keeps_the_lines(fakes, repo, monkeypatch):
    """2026-11-09 VR-MAP2: an operator `plans:` commit (docs/progress only) landed while the
    gate ran and the run ended as a tooling ERROR; a docs-only move is noted, not an error."""
    set_rules, calls = fakes
    set_rules(*rules(UI))
    host_half(repo, "HD")
    seen = []

    def run_cmd(argv, cwd, timeout):
        if argv == ["git", "rev-parse", "HEAD"]:
            seen.append(1)
            if len(seen) > 1:
                return 0, "c" * 40
        return G.default_run_cmd(argv, cwd, timeout)
    monkeypatch.setattr(G, "docs_only_since", lambda r, a, b: b == "c" * 40)
    rc, out = run_calls(repo, "HD", "--regression", "subset:ui", run_cmd=run_cmd)
    text = lines_of(repo, "HD")
    assert "FAIL: GATE HEAD moved" not in text
    assert "NOTE: HEAD moved during the run by docs-only commits" in text
    assert json.load(open(gate_file(repo, "HD", "latest/calls.json")))["result"] != "ERROR"


def test_verify_mismatch_runs_no_call(fakes, repo):
    set_rules, calls = fakes
    bad = {"tool": "execute_luau", "match": "verifyLive",
           "text": "MISMATCH tests/S28_check.lua live=00000000 head=1dd2c64f\n"
                   "VERIFY matched=0/1 mismatched=1 unresolved=0 skipped=0"}
    set_rules(*rules(UI, verify=bad))
    host_half(repo, "V1")
    rc, out = run_calls(repo, "V1", "--regression", "subset:ui")
    assert rc == 2, out
    text = lines_of(repo, "V1")
    assert "FAIL: GATE verify PRE-PLAY - matched=0/1 mismatched=1" in text
    assert not any(x.startswith("CALL ") for x in text.splitlines())
    assert tool_calls(calls, "solo_playtest") == []
    assert not any(".run(" in c["args"].get("code", "") for c in calls())
    v = json.load(open(gate_file(repo, "V1", "latest/calls.json")))
    assert v["result"] == "ERROR" and v["tooling"] == "verify"


def test_group_budget_makes_a_hung_group_unknown_and_the_run_moves_on(fakes, repo):
    set_rules, calls = fakes
    off, comm = rules(UI, extra_comm=[{"tool": "eval_server_runtime", "match": "S.seed",
                                       "text": "PASS: seed\nINFO unitId=77", "sleep": 4}])
    set_rules(off, comm)
    host_half(repo, "B1")
    rc, out = run_calls(repo, "B1", "--regression", "subset:ui", "--group-min", "0.05")
    assert rc == 1, out
    text = lines_of(repo, "B1")
    assert re.search(r"^FAIL: GATE call 7 timeout - suite group S49 over its 0\.05 min budget", text, re.M)
    assert not any("clientCorrections1" in c["args"].get("code", "") for c in calls())
    assert any("clientFog" in c["args"].get("code", "") for c in calls())   # S46 still ran (last)
    v = json.load(open(gate_file(repo, "B1", "latest/calls.json")))
    assert v["rows"]["S49"]["verdict"] == "UNKNOWN" and v["rows"]["S46"]["verdict"] == "PASS"
    assert sum(1 for c in calls() if "S.seed" in c["args"].get("code", "")) == 1   # never retried


def test_two_mcp_failures_in_a_row_are_a_tooling_error(fakes, repo):
    set_rules, calls = fakes
    off, comm = rules(UI, extra_comm=[{"tool": "solo_playtest", "match": "start", "exit": True}])
    set_rules(off, comm)
    host_half(repo, "T1")
    rc, out = run_calls(repo, "T1", "--regression", "subset:ui")
    assert rc == 2, out
    v = json.load(open(gate_file(repo, "T1", "latest/calls.json")))
    assert v["result"] == "ERROR" and "MCP connect/transport failures in a row" in v["error"]


def test_studio_lock_held_by_another_sprint_refuses_and_is_left_alone(fakes, repo, lock_dir):
    set_rules, calls = fakes
    set_rules(*rules(UI))
    host_half(repo, "L1")
    (lock_dir / "studio.lock").write_text("coordinator 2026-10-27T10:00:00Z OTHER-1 playtest\n")
    rc, out = run_calls(repo, "L1", "--regression", "subset:ui")
    assert rc == 2 and "studio.lock is held: coordinator 2026-10-27T10:00:00Z OTHER-1" in out[-1]
    assert calls() == []
    assert (lock_dir / "studio.lock").read_text().startswith("coordinator")
    assert not (repo / ".plan" / "tmp" / "gate" / G.LOCK_NAME).exists()
    # the runner's own lock line: taken and released around a run
    (lock_dir / "studio.lock").unlink()
    assert G.studio_lock_acquire("L1", "x\ny") is None
    assert G.studio_lock_read().split()[0] == G.STUDIO_LOCK_OWNER and "x y" in G.studio_lock_read()
    assert G.studio_lock_acquire("L2", "z").startswith(G.STUDIO_LOCK_OWNER)
    assert G.studio_lock_release("L2") is False and G.studio_lock_release("L1") is True


def test_a_long_plan_is_fetched_in_pages_and_renumbered(repo):
    """2026-10-28: Studio's MCP reply is cut at ~100,000 characters; GF-GATE1's full plan
    (68 rows, 330 CALLs) came back as 254 CALLs and every row was refused. The plan is
    fetched in pages and renumbered as one plan; a cut-off page is a clear error."""
    text = (repo / "tests" / "RegressionIndex.lua").read_text(encoding="utf-8")
    idx = G.parse_regression_index(text)
    ids = [e["id"] for e in idx["entries"]][:5]
    g = G.Gate.__new__(G.Gate)
    g.index = idx
    g.PLAN_PAGE_STEPS = 2                       # force several pages
    asked = []

    def edit(code, label):
        sel = re.search(r"\.run\(\[(=*)\[(.*?)\]\1\]\)", code, re.S).group(2).strip()
        asked.append(sel)
        return plan_for(text, sel.split(",")), None
    g.edit = edit
    whole = G.parse_plan(plan_for(text, ids))
    paged = g.plan(",".join(ids))
    assert paged["error"] is None and len(asked) > 1
    assert [(c["n"], c["vm"], c["payload"]) for c in paged["calls"]] == \
        [(c["n"], c["vm"], c["payload"]) for c in whole["calls"]]
    assert G.map_calls(paged, idx, ",".join(ids)) is not None
    # a page that comes back cut off (no closing NOTE) is reported, never guessed
    cut = plan_for(text, ids).rsplit("\nNOTE when", 1)[0] + "... (truncated)"
    g.edit = lambda code, label: (cut, None)
    g.PLAN_PAGE_STEPS = 1000
    assert "cut off" in g.plan(",".join(ids))["error"]


# ---- GF-GATE1 full-run triage 2026-10-28: bridge rows, viewport, step raises ------------------
def starts(calls):
    return sum(1 for c in calls() if c["tool"] == "solo_playtest" and c["args"].get("action") == "start")


@pytest.mark.parametrize("src, why", [
    ('local function rd(p) if io and io.read then return io.read(p) end end\nprint("PASS: x")',
     "reads the host filesystem through io.*"),
    ('-- start tools/run_s05.py first\nlocal u = "http://127.0.0.1:8431/api/grep"\nreturn "PASS: x"',
     "needs a host runner on 127.0.0.1:8431 (tools/run_s05.py)"),
])
def test_a_bridge_the_runner_cannot_run_is_unknown_not_fail(fakes, repo, monkeypatch, src, why):
    """S00 (io shim) / S05 + S13.6 (host runner ports): an honest UNKNOWN with the reason,
    never sent to Studio, never retried in a second playtest (old code: FAIL rows)."""
    monkeypatch.setattr(G, "host_port_open", lambda port, timeout=0.5: False)
    set_rules, calls = fakes
    (repo / "tests" / "S28_check.lua").write_text(src, encoding="utf-8")
    commit(repo, "S28 needs the host")
    set_rules(*rules(UI))
    host_half(repo, "BL")
    rc, out = run_calls(repo, "BL", "--regression", "subset:ui")
    assert rc == 1, out
    v = json.load(open(gate_file(repo, "BL", "latest/calls.json")))
    assert v["rows"]["S28"]["verdict"] == "UNKNOWN"
    assert {k: r["verdict"] for k, r in v["rows"].items() if k != "S28"} == {
        "S46": "PASS", "S49": "PASS", "S45": "PASS", "S04": "SKIP"}
    chk = next(c for c in v["checks"] if c["id"] == "regression.call3")
    assert chk["result"] == "UNKNOWN" and why in chk["detail"]
    assert not any("__GateBridge_" in c["args"].get("code", "") for c in calls())    # never sent
    assert starts(calls) == 3                                                    # no retry
    assert re.search(r"^FAIL: GATE call 3 not runner-executable - .*" + re.escape(why[:20]),
                     lines_of(repo, "BL"), re.M)


def test_suite_fail_lines_that_only_say_the_session_shape_is_missing_are_unknown(fakes, repo):
    """S43 in a solo playtest ("Needs a 2-client playtest"), S06/S09 relay legs in the Edit VM:
    UNKNOWN with the reason; one real FAIL among them keeps the row FAIL."""
    set_rules, calls = fakes
    gap = json.dumps({"returnValue": "FAIL: c1 - Needs a 2-client playtest (got 1 player)\n"
                                     "FAIL: c2 - Needs a 2-client playtest (got 1 player)",
                      "success": True, "output": []})
    off, comm = rules(UI, extra_comm=[{"tool": "execute_luau", "match": "__GateBridge_", "text": gap}])
    set_rules(off, comm)
    host_half(repo, "CG")
    rc, out = run_calls(repo, "CG", "--regression", "subset:ui")
    v = json.load(open(gate_file(repo, "CG", "latest/calls.json")))
    assert v["rows"]["S28"]["verdict"] == "UNKNOWN", v["rows"]["S28"]
    assert "session shape" in next(c for c in v["checks"] if c["id"] == "regression.call3")["detail"]
    real = json.dumps({"returnValue": "FAIL: c1 - Needs a 2-client playtest (got 1 player)\n"
                                      "FAIL: c2 - hp 0 want 5", "success": True, "output": []})
    off, comm = rules(UI, extra_comm=[{"tool": "execute_luau", "match": "__GateBridge_", "text": real}])
    set_rules(off, comm)
    host_half(repo, "CR")
    # --rerun all: CG's red S28 at this HEAD would make it PRE-EXISTING for CR (v0.157.40)
    rc, out = run_calls(repo, "CR", "--regression", "subset:ui", "--rerun", "all")
    v = json.load(open(gate_file(repo, "CR", "latest/calls.json")))
    assert v["rows"]["S28"]["verdict"] == "FAIL"


def test_session_shape_fail_lines_the_suite_pins_as_designed_fails_are_not_a_gap(fakes, repo):
    """2026-11-01 MV2-CL1: S03 pins its two session-shape legs as designed FAILs and the tally
    says PASS; the runner's UNKNOWN contradicted it and the sprint stopped."""
    set_rules, calls = fakes
    index = INDEX.replace('expectPass = 3, loader = "bridge"',
                          'expectPass = 0, designedFails = 2, loader = "bridge"')
    (repo / "tests" / "RegressionIndex.lua").write_text(index, encoding="utf-8")
    commit(repo, "S28 pins its two session-shape legs as designed FAILs")
    gap = json.dumps({"returnValue": "FAIL: c1 - Needs a 2-client playtest (got 1 player)\n"
                                     "FAIL: c2 - Needs a 2-client playtest (got 1 player)",
                      "success": True, "output": []})
    off, comm = rules(UI, index=index,
                      extra_comm=[{"tool": "execute_luau", "match": "__GateBridge_", "text": gap}])
    set_rules(off, comm)
    host_half(repo, "DF")
    rc, out = run_calls(repo, "DF", "--regression", "subset:ui")
    v = json.load(open(gate_file(repo, "DF", "latest/calls.json")))
    assert v["rows"]["S28"]["verdict"] == "PASS", v["rows"]["S28"]
    assert not any(c["id"] == "regression.call3" and c["result"] == "UNKNOWN"
                   for c in v["checks"]), [c for c in v["checks"] if c["id"] == "regression.call3"]


def test_each_playtest_pins_the_client_viewport_with_the_device_simulator(fakes, repo):
    """GF_UI1/GF_UI1b FAILed `SIZE 1920x1080 - the viewport is 1920x1060`: the Edit-time device
    does not hold in play. Every playtest with a client CALL now applies AU's recipe on
    client-1 after start + boot and reads the viewport back before any suite CALL."""
    set_rules, calls = fakes
    set_rules(*rules(UI))
    host_half(repo, "VP")
    rc, out = run_calls(repo, "VP", "--regression", "subset:ui")
    assert rc == 0, out
    log = calls()
    sims = [c for c in log if c["tool"] == "set_device_simulator"]
    assert len(sims) == 2                               # S49 and S46 have client CALLs; S28 none
    assert all(s["args"] == {"target": "client-1", "deviceId": "average_laptop",
                             "resolution": {"width": 1920, "height": 1080}, "pixelDensity": 96,
                             "scalingMode": "ActualResolution"} for s in sims)
    i_sim = log.index(sims[0])
    i_read = next(i for i, c in enumerate(log) if "ViewportSize" in c["args"].get("code", ""))
    i_seed = next(i for i, c in enumerate(log) if "S.seed" in c["args"].get("code", ""))
    i_boot = max(i for i, c in enumerate(log[:i_sim]) if "boot()" in c["args"].get("code", ""))
    assert i_boot < i_sim < i_read < i_seed                # after start + boot, before the suite
    assert "VIEWPORT S49 1920x1080 (set_device_simulator target=client-1" in lines_of(repo, "VP")


def test_a_studio_without_average_laptop_uses_the_next_device(fakes, repo):
    """2026-11-09 FIX-1 (slot-1): a Studio update dropped `average_laptop`; the gate tries the
    next device in PLAY_DEVICES instead of running the client CALLs at 1920x1060."""
    set_rules, calls = fakes
    off, comm = rules(UI, extra_comm=[
        {"tool": "set_device_simulator", "match": "average_laptop", "is_error": True,
         "text": '{"error":"tool_failed","message":"set_device_simulator failed for client-1: '
                 'deviceId \\"average_laptop\\" is not an available built-in device. Available: '
                 'average_macbook, average_windows, hd_1080"}'}])
    set_rules(off, comm)
    host_half(repo, "VD")
    rc, out = run_calls(repo, "VD", "--regression", "subset:ui")
    assert rc == 0, out
    devs = [c["args"]["deviceId"] for c in calls() if c["tool"] == "set_device_simulator"]
    assert devs[:2] == ["average_laptop", "average_windows"], devs
    assert "VIEWPORT S49 1920x1080 (set_device_simulator target=client-1 average_windows"         in lines_of(repo, "VD")


def test_a_viewport_that_will_not_set_is_a_tooling_unknown_never_a_ui_fail(fakes, repo):
    set_rules, calls = fakes
    off, comm = rules(UI, extra_comm=[
        {"tool": "set_device_simulator", "text": "client-1 not found", "is_error": True},
        {"tool": "eval_client_runtime", "match": "clientFog",
         "text": "FAIL: SIZE 1920x1080 - the viewport is 1920x1060 but the row claims 1920x1080"}])
    set_rules(off, comm)
    host_half(repo, "VB")
    rc, out = run_calls(repo, "VB", "--regression", "subset:ui")
    assert rc == 1, out
    v = json.load(open(gate_file(repo, "VB", "latest/calls.json")))
    assert v["rows"]["S46"]["verdict"] == "UNKNOWN"           # the UI FAIL is the tooling's
    vp = next(c for c in v["checks"] if c["id"] == "regression.viewport.S46")
    assert vp["result"] == "UNKNOWN" and "1920x1060, not 1920x1080" in vp["detail"] \
        and "client-1 not found" in vp["detail"]
    assert "VIEWPORT S46 tooling error - the play client viewport is 1920x1060" in lines_of(repo, "VB")


def test_a_step_whose_own_luau_raises_is_a_fail_not_a_tool_unknown(fakes, repo):
    """UI_03a/04a/05a/V1 were UNKNOWN because MatchService:ForcePhase raised inside the step
    ("no wave config for wave 0 in phase Combat"): the step ran and crashed - FAIL, no retry."""
    set_rules, calls = fakes
    raised = json.dumps({"ok": False, "bridge": "ok", "result": None, "output": [],
                         "error": "ServerScriptService.Server.Services.MatchService:437: MatchService: "
                                  "no wave config for wave 0 in phase Combat\nuser_code:1"})
    off, comm = rules(UI, extra_comm=[{"tool": "eval_client_runtime", "match": "clientFog",
                                       "text": raised}])
    set_rules(off, comm)
    host_half(repo, "LR")
    rc, out = run_calls(repo, "LR", "--regression", "subset:ui")
    assert rc == 1, out
    v = json.load(open(gate_file(repo, "LR", "latest/calls.json")))
    assert v["rows"]["S46"]["verdict"] == "FAIL"
    chk = next(c for c in v["checks"] if c["id"] == "regression.call5")
    assert chk["result"] == "FAIL" and "MatchService:437" in chk["detail"]
    assert starts(calls) == 3                                                    # no retry
    assert re.search(r"^FAIL: GATE call 5 raised - ERROR: ServerScriptService", lines_of(repo, "LR"), re.M)


def _pre_gate(tmp_path, monkeypatch, own=(), changed=(), old_entry=None):
    """A Gate with two stored scripted runs: B1 (older, S39 PASS) and C1 (newer, S39/S48 red)."""
    import json as _j
    from foundry_coordinator.projects.animaluprising import studio_gate as SG
    repo = tmp_path / "game"
    for sprint, head, fin, rows in (
            ("B1", "a" * 40, 100.0, {"S39": "PASS", "S48": "PASS", "UI_1": "FAIL"}),
            ("C1", "b" * 40, 200.0, {"S39": "FAIL", "S48": "UNKNOWN"})):
        d = repo / ".plan" / "tmp" / "gate" / sprint
        d.mkdir(parents=True)
        (d / f"{head[:12]}.calls.json").write_text(_j.dumps({
            "head": head, "sprint": sprint, "run_id": f"{sprint}-r", "finished": fin,
            "result": "FAIL", "rows": {k: {"verdict": v, "fresh": True,
                                           "fail_lines": [f"FAIL: {k} broke"]}
                                       for k, v in rows.items()}}))
    g = SG.Gate.__new__(SG.Gate)
    g.repo, g.sprint, g.head = str(repo), "X1", "c" * 40
    g.gate_dir = str(repo / ".plan" / "tmp" / "gate" / "X1")
    entries = [{"id": "S39", "file": "S39_check"}, {"id": "S48", "file": "S48_check"},
               {"id": "UI_1", "file": "UI_1_check"}]
    g.index = {"entries": entries}
    monkeypatch.setattr(SG, "suite_reader", lambda repo, rev: (lambda f: ""))
    monkeypatch.setattr(SG, "load_index", lambda repo, rev: {"entries": [
        old_entry or entries[0]] + entries[1:]})
    g._changed_since = lambda v, head, memo: list(changed)
    g._own_files = lambda memo: set(own)
    return g


def test_rows_red_on_master_and_untouched_are_pre_existing(tmp_path, monkeypatch):
    """2026-10-29: legacy rows red on master failed every sprint whose selection held them.
    The newest run on HEAD's history decides; a red row nothing touched since is skipped."""
    g = _pre_gate(tmp_path, monkeypatch, changed=["docs/x.md", "tests/RegressionIndex.lua"])
    out = g.preexisting_plan(["S39", "S48", "UI_1"], "docs/progress/X1_PLAN.md")
    assert sorted(out) == ["S39", "S48", "UI_1"]
    assert out["S39"]["sprint"] == "C1" and out["S39"]["fail"] == "FAIL: S39 broke"


def test_a_touched_or_own_or_changed_entry_row_is_never_pre_existing(tmp_path, monkeypatch):
    g = _pre_gate(tmp_path, monkeypatch, changed=["tests/S39_check.lua"])
    assert "S39" not in g.preexisting_plan(["S39", "S48"], "p")          # changed since
    g = _pre_gate(tmp_path / "b", monkeypatch, own=["tests/S48_check.lua"])
    assert "S48" not in g.preexisting_plan(["S39", "S48"], "p")          # the sprint touched it
    g = _pre_gate(tmp_path / "c", monkeypatch, own=["tests/GateRunner.lua"])
    assert g.preexisting_plan(["S39", "S48"], "p") == {}                  # it changed the harness
    g = _pre_gate(tmp_path / "d", monkeypatch, changed=["tests/RegressionIndex.lua"],
                  old_entry={"id": "S39", "file": "S39_check", "expectPass": 3})
    out = g.preexisting_plan(["S39", "S48"], "p")
    assert "S39" not in out and "S48" in out                              # its own entry moved


def test_another_sprints_red_row_is_pre_existing_and_never_fails_the_run(fakes, repo):
    """2026-10-29 end to end: sprint CG saw S28 red; sprint CR at the same code skips it as
    PRE-EXISTING (a SKIP line, not run, not a failure) and its finish can pass."""
    set_rules, calls = fakes
    gap = json.dumps({"returnValue": "FAIL: c1 - hp 0 want 5", "success": True, "output": []})
    off, comm = rules(UI, extra_comm=[{"tool": "execute_luau", "match": "__GateBridge_", "text": gap}])
    set_rules(off, comm)
    host_half(repo, "CG")
    run_calls(repo, "CG", "--regression", "subset:ui")
    v = json.load(open(gate_file(repo, "CG", "latest/calls.json")))
    assert v["rows"]["S28"]["verdict"] == "FAIL"
    set_rules(*rules([x for x in UI if x != "S28"]))          # Studio runs the rest only
    host_half(repo, "CR")
    rc, out = run_calls(repo, "CR", "--regression", "subset:ui")
    assert rc == 0, out
    v = json.load(open(gate_file(repo, "CR", "latest/calls.json")))
    assert v["rows"]["S28"]["verdict"] == "PRE_EXISTING" and v["counts"]["pre_existing"] >= 1
    assert "S28" not in [f["row"] for f in v["failures"]]
    text = lines_of(repo, "CR")
    assert "SKIP: GATE suite S28 - PRE-EXISTING: red at" in text and "(CG run" in text
    assert "FAIL: GATE suite S28" not in text


def test_capture_ready_is_taken_by_the_runner_before_the_next_call(fakes, repo):
    """2026-10-29 AS-P5: the suite staged the frame and printed CAPTURE_READY, then the next
    CALL restored the scene: nothing ever took the frame. The runner takes it now."""
    set_rules, calls = fakes
    off, comm = rules(UI, extra_comm=[
        {"tool": "eval_client_runtime", "match": "clientFog",
         "text": "PASS: fog\nCAPTURE_READY docs/evidence/CQ/frame.png runtime=playtest subject=Rat#1"},
        {"tool": "capture_screenshot", "text": "{}", "png": [1920, 1080]}])
    set_rules(off, comm)
    host_half(repo, "CQ")
    rc, out = run_calls(repo, "CQ", "--regression", "subset:ui", "--rerun", "all")
    assert (repo / "docs" / "evidence" / "CQ" / "frame.png").is_file()
    text = lines_of(repo, "CQ")
    assert "CAPTURE docs/evidence/CQ/frame.png runtime=playtest subject=Rat#1" in text
    assert "PASS: CAPTURE docs/evidence/CQ/frame.png 1920x1080" in text
    v = json.load(open(gate_file(repo, "CQ", "latest/calls.json")))
    assert "PASS: CAPTURE docs/evidence/CQ/frame.png" in v["raw_results"]["captures"]


def test_capture_ready_jpg_is_converted(fakes, repo):
    """2026-10-30 GF-LOOP1: the plan's frame is a .jpg; CAPTURE_READY took only .png, so
    the session grabbed the window instead and that capture never counted."""
    set_rules, _ = fakes
    off, comm = rules(UI, extra_comm=[
        {"tool": "eval_client_runtime", "match": "clientFog",
         "text": "PASS: fog\nCAPTURE_READY docs/evidence/CJ/next.jpg runtime=playtest"},
        {"tool": "capture_screenshot", "text": "{}", "png": [64, 32]}])
    set_rules(off, comm)
    host_half(repo, "CJ")
    run_calls(repo, "CJ", "--regression", "subset:ui", "--rerun", "all")
    f = repo / "docs" / "evidence" / "CJ" / "next.jpg"
    text = lines_of(repo, "CJ")
    if "JPEG conversion failed" in text:
        pytest.skip("the fake PNG is not decodable here")
    assert f.is_file() and f.read_bytes()[:3] == b"\xff\xd8\xff"
    assert "CAPTURE docs/evidence/CJ/next.jpg runtime=playtest" in text
    assert "PASS: CAPTURE docs/evidence/CJ/next.jpg 64x32" in text


def test_capture_ready_outside_the_sprints_evidence_is_refused(fakes, repo):
    set_rules, _ = fakes
    off, comm = rules(UI, extra_comm=[
        {"tool": "eval_client_runtime", "match": "clientFog",
         "text": "PASS: fog\nCAPTURE_READY docs/evidence/OTHER/x.png runtime=playtest"},
        {"tool": "capture_screenshot", "text": "{}", "png": [1920, 1080]}])
    set_rules(off, comm)
    host_half(repo, "CR2")
    run_calls(repo, "CR2", "--regression", "subset:ui", "--rerun", "all")
    assert not (repo / "docs" / "evidence" / "OTHER" / "x.png").exists()
    assert "FAIL: CAPTURE docs/evidence/OTHER/x.png - refused" in lines_of(repo, "CR2")


def test_a_leftover_playtest_at_verify_is_stopped_and_verify_retried(fakes, repo):
    """2026-10-30 AS-P7: a playtest the session left running made PRE-PLAY verify fail
    ("Edit datamodel is not available in Play mode") and the sprint was BLOCKED as stale sync."""
    set_rules, calls = fakes
    playing = {"tool": "execute_luau", "match": "verifyLive", "times": 1, "is_error": True,
               "text": "Edit datamodel is not available in Play mode"}
    set_rules(*rules(UI, extra_off=[playing]))
    host_half(repo, "PM")
    rc, out = run_calls(repo, "PM", "--regression", "subset:ui")
    text = lines_of(repo, "PM")
    assert "NOTE PRE-PLAY verify hit Play mode" in text, text[-2000:]
    assert "FAIL: GATE verify PRE-PLAY" not in text
    assert tool_calls(calls, "solo_playtest")                      # stopped, then played


def _png(w, h):
    import struct
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", w, h) + b"\x08\x02\x00\x00\x00"


def _capture_gate(tmp_path, shot):
    from foundry_coordinator.projects.animaluprising import studio_gate as G
    g = object.__new__(G.Gate)
    g.sprint, g.repo, g.lines, g.capture_log, g.call_timeout = "CS", str(tmp_path), None, [], 30
    sized = []
    g.set_play_viewport = lambda label, sink, size=None: sized.append(size) or None
    g._community = type("C", (), {"call_tool": lambda self, tool, args, timeout=0: {
        "is_error": False, "text": "{}", "images": [("image/png", shot(sized))]}})()
    return g, sized


def test_capture_ready_sizes_a_phone_frame_and_restores_the_play_viewport(tmp_path):
    """2026-10-31 GF-RT1: phone frames were taken at 1920x1080 and saved under phone names;
    the sprint could never produce a valid lunchbox_390x844.png (23 attempts)."""
    from foundry_coordinator.projects.animaluprising.studio_gate import capture_size
    assert capture_size("docs/evidence/X/a_390x844.png") == (390, 844)
    assert capture_size("docs/evidence/X/a.png", "viewport=844x390 runtime=playtest") == (844, 390)
    assert capture_size("docs/evidence/X/a.png") is None
    assert capture_size("docs/evidence/X/a_10x10.png") is None
    g, sized = _capture_gate(tmp_path, lambda s: _png(*(s[-1] or (1920, 1080))))
    g.capture_ready("CAPTURE_READY docs/evidence/CS/lunch_390x844.png runtime=playtest")
    assert sized == [(390, 844), None]                  # sized, then restored
    assert (tmp_path / "docs/evidence/CS/lunch_390x844.png").is_file()
    assert "PASS: CAPTURE docs/evidence/CS/lunch_390x844.png 390x844 written by the runner " \
        "at CAPTURE_READY" in g.capture_log


def test_capture_ready_never_writes_a_frame_of_the_wrong_size(tmp_path):
    g, sized = _capture_gate(tmp_path, lambda s: _png(1920, 1080))
    g.capture_ready("CAPTURE_READY docs/evidence/CS/lunch_844x390.png runtime=playtest")
    assert not (tmp_path / "docs/evidence/CS/lunch_844x390.png").exists()
    assert any("FAIL: CAPTURE docs/evidence/CS/lunch_844x390.png - got 1920x1080, want 844x390"
               in ln for ln in g.capture_log)
    g.capture_ready("CAPTURE_READY docs/evidence/CS/plain.png runtime=playtest")   # no size named
    assert (tmp_path / "docs/evidence/CS/plain.png").is_file() and len(sized) == 2


MODAL = "Lighting Technology Migration"
MODAL_FAIL = "Studio's Lighting Technology Migration window could not be hidden"


class _Desktop:
    """A slot's X desktop behind a fake xdotool: {window id: title} of the visible windows."""

    def __init__(self, monkeypatch, windows, tool="/usr/bin/xdotool", platform="linux"):
        self.windows, self.log, self.stuck, self.answer = dict(windows), [], False, {}
        monkeypatch.setattr(G, "sys", type("S", (), {"platform": platform}))
        monkeypatch.setattr(G.shutil, "which", lambda name: tool if name == "xdotool" else None)
        monkeypatch.setattr(G.subprocess, "run", self.run)
        monkeypatch.setattr(G.time, "sleep", lambda s: self.log.append("settle"))

    def run(self, argv, **kw):
        assert argv[0] == "/usr/bin/xdotool" and 0 < kw["timeout"] <= 10
        self.log.append(" ".join(argv[1:]))
        reply = self.answer.get(argv[1])
        if isinstance(reply, Exception):
            raise reply
        if reply:
            return subprocess.CompletedProcess(argv, *reply)
        if argv[1] == "search":
            assert argv[2:4] == ["--onlyvisible", "--name"] and len(argv) == 5
            ids = [w for w, title in self.windows.items() if re.search(argv[4], title)]
            return subprocess.CompletedProcess(argv, 0 if ids else 1, "".join(f"{i}\n" for i in ids), "")
        assert argv[1] == "windowunmap" and len(argv) == 3, argv       # never close, kill or click
        if not self.stuck:
            del self.windows[argv[2]]
        return subprocess.CompletedProcess(argv, 0, "", "")

    def gate(self, tmp_path):
        def shot(sized):
            self.log.append("screenshot")
            return _png(*((sized and sized[-1]) or (1920, 1080)))
        return _capture_gate(tmp_path, shot)


SEARCH = f"search --onlyvisible --name ^{MODAL}$"


def test_capture_ready_hides_the_lighting_migration_window_before_the_screenshot(
        tmp_path, monkeypatch):
    """Studio's native "Lighting Technology Migration" window over the game view is put away
    before the picture; when that fails, the picture fails."""
    d = _Desktop(monkeypatch, {"41": MODAL, "42": MODAL})
    g, sized = d.gate(tmp_path)
    g.capture_ready("CAPTURE_READY docs/evidence/CS/a_390x844.png runtime=playtest")
    assert d.log == [SEARCH, "windowunmap 41", "windowunmap 42", "settle", SEARCH, "screenshot"]
    assert sized == [(390, 844), None]
    assert (tmp_path / "docs/evidence/CS/a_390x844.png").is_file()
    assert any(ln.startswith("NOTE: CAPTURE docs/evidence/CS/a_390x844.png - hid Studio's " + MODAL)
               for ln in g.capture_log)
    assert any(ln.startswith("PASS: CAPTURE") for ln in g.capture_log)


@pytest.mark.parametrize("stuck, answer", [
    (True, {}),
    (False, {"search": (1, "", "Error: Can't open display: :1")}),
    (False, {"search": (2, "", "")}),
    (False, {"search": (0, "not-an-id\n", "")}),
    (False, {"search": subprocess.TimeoutExpired("xdotool", 5)}),
    (False, {"search": OSError("exec failed")}),
    (False, {"windowunmap": (1, "", "BadWindow")}),
    (False, {"windowunmap": subprocess.TimeoutExpired("xdotool", 5)}),
])
def test_a_modal_that_cannot_be_hidden_fails_the_capture_and_restores_the_viewport(
        tmp_path, monkeypatch, stuck, answer):
    d = _Desktop(monkeypatch, {"41": MODAL})
    d.stuck, d.answer = stuck, answer
    g, sized = d.gate(tmp_path)
    rel = "docs/evidence/CS/a_390x844.png"
    g.capture_ready(f"CAPTURE_READY {rel} runtime=playtest")
    assert [ln for ln in g.capture_log if ln.startswith("FAIL:")] == [f"FAIL: CAPTURE {rel} - {MODAL_FAIL}"]
    assert not any(ln.startswith("PASS:") for ln in g.capture_log)
    assert "screenshot" not in d.log and not (tmp_path / rel).exists()
    assert sized == [(390, 844), None]


def test_only_the_exact_modal_title_is_touched_and_no_window_captures_as_before(
        tmp_path, monkeypatch):
    others = {"1": "[SLOT-A] Game - Roblox Studio", "2": f"{MODAL} Guide", "3": f"About {MODAL}"}
    d = _Desktop(monkeypatch, others)
    g, _ = d.gate(tmp_path)
    g.capture_ready("CAPTURE_READY docs/evidence/CS/a.png runtime=playtest")
    assert d.log == [SEARCH, "screenshot"] and d.windows == others
    assert g.capture_log == [
        "CAPTURE docs/evidence/CS/a.png runtime=playtest",
        "PASS: CAPTURE docs/evidence/CS/a.png 1920x1080 written by the runner at CAPTURE_READY"]
    d.windows["4"] = MODAL
    g.capture_ready("CAPTURE_READY docs/evidence/CS/b.png runtime=playtest")
    assert d.windows == others and "windowunmap 4" in d.log


@pytest.mark.parametrize("tool, platform", [(None, "linux"), ("/usr/bin/xdotool", "win32")])
def test_hiding_the_modal_is_a_no_op_without_xdotool_or_off_linux(
        tmp_path, monkeypatch, tool, platform):
    d = _Desktop(monkeypatch, {"41": MODAL}, tool=tool, platform=platform)
    g, _ = d.gate(tmp_path)
    g.capture_ready("CAPTURE_READY docs/evidence/CS/a.png runtime=playtest")
    assert d.log == ["screenshot"] and d.windows == {"41": MODAL}
    assert (tmp_path / "docs/evidence/CS/a.png").is_file()
    assert not any(ln.startswith(("NOTE:", "FAIL:")) for ln in g.capture_log)



def test_a_regression_suites_own_frame_is_skipped_not_failed(tmp_path):
    """2026-11-02 AS-AI1: its merge gate re-ran AS_P5 as regression; AS_P5's check staged its
    own frame (docs/evidence/AS-P5/...), the runner refused it as "not under
    docs/evidence/AS-AI1/" with a FAIL line, and the gate went red although every suite
    passed (AS_P5 12/12, AS_V00, AS_AI1). Another sprint's frame is a NOTE (not this
    sprint's evidence, nothing written); a path outside docs/evidence/ still fails."""
    g, sized = _capture_gate(tmp_path, lambda s: _png(1920, 1080))
    g.capture_ready("CAPTURE_READY docs/evidence/AS-P5/proxy_telegraph.png runtime=playtest",
                    suite="AS_P5")
    assert not any(ln.startswith("FAIL:") for ln in g.capture_log), g.capture_log
    assert any(ln.startswith("NOTE: CAPTURE docs/evidence/AS-P5/proxy_telegraph.png") and
               "another sprint" in ln for ln in g.capture_log)
    assert not (tmp_path / "docs/evidence/AS-P5/proxy_telegraph.png").exists() and not sized
    # still refused: outside docs/evidence/, a suite writing into a third sprint's folder, the
    # sprint's own suite in the wrong folder, or no suite known (the 2026-10-29 rule)
    for bad, suite in (("assets/x.png", "AS_P5"), ("docs/evidence/../src/x.png", "AS_P5"),
                       ("docs/evidence/x.png", "AS_P5"), ("docs/evidence/GF-X/a.png", "AS_P5"),
                       ("docs/evidence/AS-P5/a.png", ""), ("docs/evidence/OTHER/a.png", "CS")):
        g.capture_log.clear()
        g.capture_ready(f"CAPTURE_READY {bad} runtime=playtest", suite=suite)
        assert any(ln.startswith(f"FAIL: CAPTURE {bad}") for ln in g.capture_log), (bad, suite)

_PLAN_6S2 = """# FIN-6s2

## Files this sprint may change
- `docs/progress/CS_PLAN.md`
- `docs/evidence/VIS-1a/**/*.png`, `docs/evidence/VIS-1b/**/*.png` (the re-shot frames)
- `docs/evidence/VIS-9/**` (no image glob)
- `docs/evidence/VIS-8/**/*.lua`
- `src/x/**/*.png`

## Acceptance
- `docs/evidence/VIS-7/**/*.png` (outside the section)
"""


def _plan_gate(tmp_path):
    g, sized = _capture_gate(tmp_path, lambda s: _png(1920, 1080))
    (tmp_path / "docs/progress").mkdir(parents=True)
    (tmp_path / "docs/progress/CS_PLAN.md").write_text(_PLAN_6S2, encoding="utf-8")
    return g, sized


def test_a_capture_the_sprints_plan_lists_by_image_glob_is_taken(tmp_path):
    """2026-11-30 FIN-6s2: the sprint re-shoots VIS-1a's frames, whose paths the test library
    fixes under docs/evidence/VIS-1a/; its plan lists docs/evidence/VIS-1a/**/*.png, yet every
    capture was refused as "not under docs/evidence/FIN-6s2/"."""
    g, _ = _plan_gate(tmp_path)
    rel = "docs/evidence/VIS-1a/inv_shop/INV.open__1_before_1920x1080.png"
    g.capture_ready(f"CAPTURE_READY {rel} runtime=playtest", suite="VIS_1a_s0")
    assert (tmp_path / rel).is_file(), g.capture_log
    assert f"CAPTURE {rel} allowed by plan glob docs/evidence/VIS-1a/**/*.png "         "(docs/progress/CS_PLAN.md)" in g.capture_log
    assert f"PASS: CAPTURE {rel} 1920x1080 written by the runner at CAPTURE_READY" in g.capture_log
    g.capture_log.clear()                                  # `**` is any depth, none too
    g.capture_ready("CAPTURE_READY docs/evidence/VIS-1b/a/b/c_1920x1080.png runtime=playtest")
    g.capture_ready("CAPTURE_READY docs/evidence/VIS-1b/top_1920x1080.png runtime=playtest")
    assert not any(ln.startswith("FAIL:") for ln in g.capture_log), g.capture_log
    # the sprint's own folder needs no plan line, as before
    g.capture_log.clear()
    g.capture_ready("CAPTURE_READY docs/evidence/CS/own_1920x1080.png runtime=playtest")
    assert not any("plan glob" in ln for ln in g.capture_log)
    assert (tmp_path / "docs/evidence/CS/own_1920x1080.png").is_file()


def test_a_plan_glob_wins_over_the_other_sprints_regression_skip(tmp_path):
    """2026-11-30 FIN-6s2: run as VIS-1a's own suite (VIS_1a), the frame was skipped as "another
    sprint's frame" before the plan glob was looked at; a frame the plan does not list still is."""
    g, _ = _plan_gate(tmp_path)
    rel = "docs/evidence/VIS-1a/inv_shop/INV.open__1_before_1920x1080.png"
    g.capture_ready(f"CAPTURE_READY {rel} runtime=playtest", suite="VIS_1a")
    assert (tmp_path / rel).is_file(), g.capture_log
    assert not any("skipped" in ln for ln in g.capture_log), g.capture_log
    g.capture_log.clear()
    g.capture_ready("CAPTURE_READY docs/evidence/VIS-1c/a_1920x1080.png runtime=playtest", suite="VIS_1c")
    assert any("skipped: another sprint's frame" in ln for ln in g.capture_log), g.capture_log
    assert not (tmp_path / "docs/evidence/VIS-1c/a_1920x1080.png").exists()


def test_a_capture_the_plan_does_not_list_is_still_refused(tmp_path):
    g, sized = _plan_gate(tmp_path)
    for bad in ("docs/evidence/VIS-1c/x/a_1920x1080.png",        # not listed
                "docs/evidence/VIS-7/a_1920x1080.png",           # listed outside the section
                "docs/evidence/VIS-1a/a_1920x1080.jpg",          # listed glob is .png only
                "src/x/a.png"):                                  # listed, not under docs/evidence/
        g.capture_log.clear()
        g.capture_ready(f"CAPTURE_READY {bad} runtime=playtest", suite="VIS_1c_s0")
        assert any(ln.startswith(f"FAIL: CAPTURE {bad} - refused") for ln in g.capture_log), bad
        assert not (tmp_path / bad).exists()
    assert not sized


def test_a_plan_glob_never_lets_dotdot_out(tmp_path):
    g, _ = _plan_gate(tmp_path)
    for bad in ("docs/evidence/VIS-1a/../../../src/a.png",
                "docs/evidence/VIS-1a/../VIS-1c/a.png",
                "docs/evidence/VIS-1a/x/../../../../outside.png"):
        g.capture_log.clear()
        g.capture_ready(f"CAPTURE_READY {bad} runtime=playtest")
        assert any(ln.startswith(f"FAIL: CAPTURE {bad} - refused") for ln in g.capture_log), bad
    assert not (tmp_path / "src").exists() and not (tmp_path.parent / "outside.png").exists()


def test_a_listed_glob_that_is_not_an_image_glob_lets_nothing_in(tmp_path):
    from foundry_coordinator.projects.animaluprising.studio_gate import plan_capture_glob
    g, _ = _plan_gate(tmp_path)
    for bad in ("docs/evidence/VIS-9/a_1920x1080.png",            # `docs/evidence/VIS-9/**`
                "docs/evidence/VIS-8/a.png"):                    # `.../**/*.lua`
        g.capture_log.clear()
        g.capture_ready(f"CAPTURE_READY {bad} runtime=playtest")
        assert any(ln.startswith(f"FAIL: CAPTURE {bad} - refused") for ln in g.capture_log), bad
    assert plan_capture_glob(_PLAN_6S2, "docs/evidence/VIS-9/a.png") is None
    assert plan_capture_glob(_PLAN_6S2, "docs/evidence/VIS-1a/q/a.png") ==         "docs/evidence/VIS-1a/**/*.png"


def test_a_red_run_on_code_the_sprints_base_never_had_is_not_a_baseline(tmp_path, monkeypatch):
    """2026-10-31 MV2-V1: MV2-11's UseV2-on run was red on S15/UI_02a..05a/UI_POLISH1, MV2-11
    reverted the flip, and MV2-V1 flipped it again: those reds were MV2-V1's own change, yet
    they were skipped as pre-existing. A run whose code differs from the sprint's base in the
    src files the sprint changed is no baseline; an older run that matches still decides."""
    g = _pre_gate(tmp_path, monkeypatch, own=["src/shared/Config/MapGen.lua"])
    g._own_base = lambda memo: "base"
    g.run_cmd = lambda cmd, cwd, t: (0, "src/shared/Config/MapGen.lua" if "b" * 40 in cmd else "")
    out = g.preexisting_plan(["S39", "S48", "UI_1"], "p")
    assert "S39" not in out and "S48" not in out          # C1 (flag on) skipped; B1 had them green
    assert out["UI_1"]["sprint"] == "B1"                   # red at the matching older run


def test_the_sprints_own_suite_reruns_after_a_test_or_src_change(fakes, repo):
    """2026-11-04 POL-1: the sprint's own suite carries only while no src/ or tests/ file
    changed since its PASS; a code change runs it again."""
    set_rules, calls = fakes
    set_rules(*rules(UI))
    host_half(repo, "R1")
    rc, out = run_calls(repo, "R1", "--regression", "subset:ui")
    assert rc == 0, out
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "changed.lua").write_text("return 1\n", encoding="utf-8")
    commit(repo, "code change")
    set_rules(*rules(["S28"]))
    host_half(repo, "R1")
    n0 = len(calls())
    rc, out = run_calls(repo, "R1", "--suites", "S28", "--rerun", "failed")
    assert rc == 0, out
    run = next(c for c in calls()[n0:] if ".run(" in c["args"].get("code", ""))
    assert "S28" in run["args"]["code"]
    assert "CARRIED" not in lines_of(repo, "R1")


def test_a_verify_still_syncing_is_rerun_before_it_is_called_stale(fakes, repo, monkeypatch):
    """2026-11-04 POL-3: the gate verified 30 s after the auto-heal reopened the TEST place,
    while Rojo's first sync was still running, and called it stale; the next auto-heal then
    restarted Rojo and the reopen rate limit left Studio unsynced. With --sync-wait-s a failed
    PRE-PLAY verify is re-run until it passes or the wait is spent."""
    set_rules, calls = fakes
    monkeypatch.setattr(G.time, "sleep", lambda s: None)
    bad = {"tool": "execute_luau", "match": "verifyLive", "times": 2,
           "text": "MISMATCH tests/S28_check.lua live=00000000 head=1dd2c64f\n"
                   "VERIFY matched=0/1 mismatched=1 unresolved=0 skipped=0"}
    off, comm = rules(UI)
    set_rules([bad] + off, comm)
    host_half(repo, "V2")
    rc, out = run_calls(repo, "V2", "--regression", "subset:ui", "--sync-wait-s", "60")
    assert rc == 0, out
    text = lines_of(repo, "V2")
    assert "NOTE PRE-PLAY verify re-run for 30 s while Studio synced: PASS" in text
    assert any(".run(" in c["args"].get("code", "") for c in calls())


def test_edit_only_fresh_row_still_records_both_boot_pass_lines(fakes, repo, lock_dir):
    """v0.181.67: VR-AS21/22 (2026-11-05) ran only Edit-DM rows fresh. No suite group started
    a playtest, so boot CALLs 1-2 never ran and gate.ps1 -Finish failed on 0 boot PASS lines
    (the one earlier PASS worked only because every row was carried). A fresh run whose groups
    never booted now runs one boot-only playtest, and the ledger keeps the boot evidence."""
    set_rules, calls = fakes
    set_rules(*rules(["S45"]))
    head = host_half(repo, "C7")
    rc, out = run_calls(repo, "C7", "--regression", "S45")
    assert rc == 0, out
    text = lines_of(repo, "C7")
    ls = text.splitlines()
    assert sum(1 for x in ls if x.startswith("PASS: BOOT counts")) == 2
    assert any("boot-only playtest" in x for x in ls)
    assert finish_would_pass(text)
    v = json.load(open(gate_file(repo, "C7", f"{head[:12]}.calls.json")))
    assert v["result"] == "PASS" and "PASS: BOOT counts" in v["evidence"]["boot"]
    boots = [c for c in calls() if "boot()" in c["args"].get("code", "")]
    assert len(boots) == 2                                   # one server + one client, once


def test_a_row_that_plays_still_boots_once_per_playtest_only(fakes, repo, lock_dir):
    """v0.181.67 keeps the per-playtest boot: a run whose group started a playtest gets no
    extra boot-only playtest."""
    set_rules, calls = fakes
    set_rules(*rules(UI))
    host_half(repo, "C8")
    rc, out = run_calls(repo, "C8", "--regression", "subset:ui")
    assert rc == 0, out
    ls = lines_of(repo, "C8").splitlines()
    assert not any("boot-only playtest" in x for x in ls)


# ---- bots mode (2026-11-13): a block of bot matches as a script ------------------------
BOT_SRC = "src/server/Dev/Playtest/BotRunner.lua"
BOT_VERIFY = {"tool": "execute_luau", "match": "verifyLive",
              "text": f"MATCH {BOT_SRC}\nVERIFY matched=1/1 mismatched=0 unresolved=0 skipped=0"}
BOT_REPORT = ("# PT report 20261113-101010 — Builder x1 seed 7\n\n- **Result:** Defeat · "
              "**Match length:** 419.69 s (6.995 min) · **Waves reached:** 2\n")
BOT_RUNS = [{"label": "C1", "persona": "Builder", "players": 1, "length": "Full", "seed": 7,
             "speedup": 4, "stopAtWave": 3},
            {"label": "C2", "persona": "Builder", "players": 4, "length": "Skirmish",
             "difficulty": "Hard", "noClient": True, "init": False}]
STAT = {"tool": "eval_server_runtime", "match": "BR\\.Status"}
STAT_DONE = {**STAT, "text": "BOTSTAT finished=true wave=2 sim=420 :: PT1 STATUS x Results wave=2 DONE"}
STAT_BUSY = {**STAT, "text": "BOTSTAT finished=false wave=1 sim=60 :: PT1 STATUS x Combat wave=1"}


def bot_rules(status, official=(), report=BOT_REPORT):
    return [*official, BOT_VERIFY], [
        PLAYER,
        {"tool": "eval_server_runtime", "match": "RunMatch",
         "text": "BOTRUN ok=true runId=20261113-101010_Builder stamp=20261113-101010 players=1 reason=nil"},
        *status,
        {"tool": "eval_server_runtime", "match": "BR\\.Report", "text": report},
        {"tool": "eval_server_runtime", "match": "BOTRESTORE", "text": "BOTRESTORE ok"}]


def run_bots(repo, sprint, runs, *extra):
    from tests.coordinator.test_studio_gate import fake_host
    if not (repo / BOT_SRC).exists():
        (repo / BOT_SRC).parent.mkdir(parents=True)
        (repo / BOT_SRC).write_text("return {}", encoding="utf-8")
        commit(repo, "the bot harness")
    rf = repo.parent / f"{sprint}_runs.json"
    rf.write_text(json.dumps({"runs": runs}), encoding="utf-8")
    out = []
    rc = G.main(["--repo", str(repo), "--timeout", "20", "--run-id", f"rid-{sprint}", "bots",
                 "--sprint", sprint, "--runs-file", str(rf), "--poll-s", "0.02", *extra],
                out=out.append, run_cmd=fake_host(repo, files_map={BOT_SRC: "abc"}))
    return rc, out


def bot_lines(repo, sprint):
    return (repo / "docs" / "progress" / f"{sprint}_bot_matches.txt").read_text(
        encoding="utf-8").splitlines()


def test_bot_runs_refuse_unknown_keys_and_wrong_types():
    runs, why = G.bot_runs([{"persona": "Builder", "length": "Full", "seed": 7}])
    assert why is None and runs == [{"label": "Builderx1_s7", "persona": "Builder",
                                     "length": "Full", "seed": 7}]
    assert G.bot_runs(BOT_RUNS)[0][1]["noClient"] is True          # BOT-3's options pass through
    for bad, word in (([], "non-empty"), ([{"persona": "Builder", "lenght": "Full"}], "unknown keys"),
                      ([{"persona": "Builder", "length": "Full", "players": "4"}], "players"),
                      ([{"persona": "Builder", "length": "Full", "hardcore": 1}], "hardcore"),
                      ([{"persona": "Builder", "length": "Full", "players": True}], "players"),
                      ([{"persona": "Builder"}], "give length"), ([{"length": "Full"}], "persona"),
                      ([{"persona": "x]] os.exit()", "length": "Full"}], "plain names"),
                      ([{"persona": "Builder", "length": "Full", "speedup": 0}], "out of range"),
                      ([{"persona": "Builder", "length": "Full"}] * 2, "one per run"),
                      ([{"persona": "B", "length": "Full", "label": "a/b"}], "plain name")):
        assert word in G.bot_runs(bad)[1], (bad, G.bot_runs(bad)[1])


def test_a_bots_block_plays_each_run_in_a_fresh_session_and_saves_its_report(
        fakes, repo, lock_dir, monkeypatch):
    set_rules, calls = fakes
    set_rules(*bot_rules([{**STAT_BUSY, "times": 2}, STAT_DONE]))
    locks, statuses = [], []
    real_acq, real_rel, real_status = G.studio_lock_acquire, G.studio_lock_release, G.Gate.status
    monkeypatch.setattr(G, "studio_lock_acquire", lambda *a: locks.append("take") or real_acq(*a))
    monkeypatch.setattr(G, "studio_lock_release",
                        lambda *a: locks.append(G.studio_lock_read()) or real_rel(*a))
    monkeypatch.setattr(G.Gate, "status", lambda self, phase, progress="": (
        statuses.append((phase, progress)), real_status(self, phase, progress))[1])
    rc, out = run_bots(repo, "B1", BOT_RUNS)
    assert rc == 0 and out[-1] == "BOTS B1 PASS", out
    # the lock: taken once, held as studio_gate for the whole block, released once
    assert locks[0] == "take" and len(locks) == 2
    assert locks[1].startswith("studio_gate ") and " B1 studio_gate bots run rid-B1" in locks[1]
    assert not (lock_dir / "studio.lock").exists()
    assert not (repo / ".plan" / "tmp" / "gate" / G.LOCK_NAME).exists()
    # each run: its own play session, the recipe, the polls, the report, the restore
    tools = [(c["tool"], c["args"].get("action") or c["args"].get("code", "")) for c in calls()
             if c["kind"] == "community" and "GetPlayers" not in c["args"].get("code", "")]
    kinds = ["start" if a == "start" else "stop" if a == "stop" else "run" if "RunMatch" in a
             else "status" if "BR.Status" in a else "report" if "BR.Report" in a
             else "restore" if "BOTRESTORE" in a else t for t, a in tools]
    kinds = [k for k in kinds if k != "get_connected_instances"]
    assert kinds == ["start", "run", "status", "status", "status", "report", "restore", "stop",
                     "start", "run", "status", "report", "restore", "stop"]
    c1, c2 = [a for _, a in tools if "RunMatch" in a]
    assert c1.index("Dev.PlaytestBots = true") < c1.index("SetEnabledForTest(false)") \
        < c1.index("MatchService):Init()") < c1.index("BR.RunMatch(")
    assert "stopAtWave" in c1 and "noClient" not in c1 and "label" not in c1
    assert "noClient" in c2 and "difficulty" in c2 and "MatchService):Init()" not in c2   # init: false
    restore = next(a for _, a in tools if "BOTRESTORE" in a)
    assert "SetEnabledForTest(nil)" in restore and "Dev.PlaytestBots = false" in restore
    # every poll is a sign of life for the coordinator's stale-status watchdog
    assert sum(1 for ph, _ in statuses if ph == "match") == 4
    st = json.load(open(gate_file(repo, "B1", "status.json")))
    assert st["mode"] == "bots" and st["phase"] == "done" and st["playing"] is False
    # the reports, where the plan expects them (and the copy a slot run brings home)
    for label in ("C1", "C2"):
        rep = repo / "docs" / "progress" / "PT_REPORTS" / f"20261113-101010_{label}.md"
        assert rep.read_text(encoding="utf-8") == BOT_REPORT
        assert gate_file(repo, "B1", f"bot_reports/{rep.name}").exists()
    ls = bot_lines(repo, "B1")
    assert ls[0].startswith("BOT MATCHES B1 at HEAD ") and "2 run(s)" in ls[0]
    assert re.fullmatch(r"BOTRUN C1 Defeat waves=2 match_s=419\.69 wall_min=[\d.]+ "
                        r"report=docs/progress/PT_REPORTS/20261113-101010_C1\.md", ls[1]), ls[1]
    assert ls[2].startswith("BOTRUN C2 Defeat ") and ls[3] == "BOT MATCHES B1 PASS: 2 of 2 run(s) finished"
    v = json.load(open(gate_file(repo, "B1", G.BOTS_FILE)))
    assert v["result"] == "PASS" and v["run_id"] == "rid-B1" and v["mode"] == "bots"
    assert [r["label"] for r in v["runs"]] == ["C1", "C2"] and v["runs"][0]["waves"] == 2


def test_a_run_over_its_budget_is_stopped_recorded_and_the_block_goes_on(fakes, repo):
    set_rules, calls = fakes
    set_rules(*bot_rules([{**STAT_BUSY, "times": 3}, {**STAT_DONE, "times": 1}, STAT_BUSY]))
    rc, out = run_bots(repo, "B2", BOT_RUNS[:1] + [{**BOT_RUNS[1], "label": "C3"}, BOT_RUNS[1]],
                       "--run-min", "0.03")
    assert rc == 1 and out[-1] == "BOTS B2 FAIL", out
    ls = bot_lines(repo, "B2")
    assert ls[1].startswith("BOTRUN C1 Defeat ")
    assert ls[2].startswith("BOTRUN C3 TIMEOUT ") and "reason=not finished after 0.03 min" in ls[2]
    assert "report=docs/progress/PT_REPORTS/20261113-101010_C3.md" in ls[2]   # Stop() renders it
    assert ls[3].startswith("BOTRUN C2 TIMEOUT ")                    # the block went on
    assert ls[4] == "BOT MATCHES B2 FAIL: 1 of 3 run(s) finished"
    code = [c["args"].get("code", "") for c in calls() if c["kind"] == "community"]
    assert sum(1 for c in code if 'BR.Stop("runner budget")' in c) == 2
    assert len(tool_calls(calls, "solo_playtest")) == 6              # 3 starts, 3 stops
    # a block budget that is spent: the rest is NOT_RUN, never started
    set_rules(*bot_rules([STAT_BUSY]))
    rc, out = run_bots(repo, "B3", BOT_RUNS, "--run-min", "0.03", "--block-min", "0.01")
    ls = bot_lines(repo, "B3")
    assert rc == 1 and ls[1].startswith("BOTRUN C1 TIMEOUT ")
    assert ls[2].startswith("BOTRUN C2 NOT_RUN ") and "the block budget" in ls[2]


def test_a_dropped_play_session_fails_its_run_and_a_gone_studio_ends_the_block(
        fakes, repo, lock_dir):
    set_rules, calls = fakes
    gone = {**STAT, "is_error": True, "text": "target_role_not_present_on_instance", "times": 3}
    set_rules(*bot_rules([gone, STAT_DONE]))
    rc, out = run_bots(repo, "B4", BOT_RUNS)
    ls = bot_lines(repo, "B4")
    assert rc == 1, out
    assert ls[1].startswith("BOTRUN C1 FAILED ") and "the play session stopped answering" in ls[1]
    assert ls[2].startswith("BOTRUN C2 Defeat ")                     # the next run still played
    assert len(tool_calls(calls, "solo_playtest")) == 4
    # the MCP servers are gone: a tooling ERROR, the block ends, the locks are released
    set_rules(*bot_rules([{**STAT, "exit": True}]))
    rc, out = run_bots(repo, "B5", BOT_RUNS)
    v = json.load(open(gate_file(repo, "B5", G.BOTS_FILE)))
    assert rc == 2 and v["result"] == "ERROR" and v["runs"] == [], out
    assert "MCP connect/transport failures in a row" in v["error"]
    assert bot_lines(repo, "B5")[-1].startswith("BOT MATCHES B5 ERROR: 0 of 2 run(s) finished - tooling")
    assert not (lock_dir / "studio.lock").exists()
    assert G.acquire_lock(str(repo), "x", "bots") is None
    G.release_lock(str(repo))


def test_a_bots_block_never_starts_on_a_busy_or_stale_studio(fakes, repo, lock_dir):
    set_rules, calls = fakes
    set_rules(*bot_rules([STAT_DONE]))
    (lock_dir / "studio.lock").write_text("ses_x 2026-11-13T10:00:00Z ECO-1 bot match M1\n")
    rc, out = run_bots(repo, "B6", BOT_RUNS)
    assert rc == 2 and "studio.lock is held: ses_x" in out[-1] and calls() == []
    (lock_dir / "studio.lock").unlink()
    # Studio is in Play (the official server's own wording): nothing is started or stopped
    set_rules(*bot_rules([STAT_DONE], official=[
        {"tool": "get_studio_state", "text": "- Current Studio Mode: Play"}]))
    rc, out = run_bots(repo, "B6", BOT_RUNS)
    v = json.load(open(gate_file(repo, "B6", G.BOTS_FILE)))
    assert rc == 2 and "Studio is in Play" in v["error"] and "nothing was stopped" in v["error"]
    assert tool_calls(calls, "solo_playtest") == []
    # recipe step 1: the live sources are not HEAD's -> no run
    off, comm = bot_rules([STAT_DONE])
    off[-1] = {**BOT_VERIFY, "text": f"MISMATCH {BOT_SRC}\nVERIFY matched=0/1 mismatched=1 unresolved=0 skipped=0"}
    set_rules(off, comm)
    rc, out = run_bots(repo, "B7", BOT_RUNS)
    v = json.load(open(gate_file(repo, "B7", G.BOTS_FILE)))
    # v0.181.370: in the words of every other stale stop (Rojo's restart, or you), not the Lead's
    from foundry_coordinator import autoheal as AH
    assert rc == 2 and "no match ran" in v["error"] and AH.infra_signature(v["error"]) == "rojo_stale"
    assert tool_calls(calls, "solo_playtest") == []
    rc, out = run_bots(repo, "B8", [{"persona": "Builder", "length": "Full", "wave": 3}])
    assert rc == 2 and "NOT READY" in out[-1] and "unknown keys ['wave']" in out[-1]
