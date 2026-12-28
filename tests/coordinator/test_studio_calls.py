"""[studio_calls] (2026-10-27, reports/STUDIO_GATE_SCRIPTED_PLAN.md): the coordinator runs a
sprint gate's Studio half for an idle session that asked with a STUDIO_GATE block.

The pipeline is a tiny fake script (written per test) that writes what the real one
leaves behind: calls_pipeline.json, the lines file, the evidence log's -Finish block, the
gate verdicts and <head12>.calls.json. The real pipeline's sequencing is tested in-process
with a fake step runner."""

from __future__ import annotations

import dataclasses
import json
import os
import textwrap
import time
from types import SimpleNamespace

import pytest

from foundry_coordinator import states as S
from foundry_coordinator import studio_calls as SC
from foundry_coordinator.adapters.scripted import ScriptedClient
from foundry_coordinator.profile import ProfileError, load
from tests.coordinator.helpers import coordinator, git, make_repo, write_profile

T1 = {"id": "T1", "title": "Gate", "spec": "Build the thing.",
      "scope": ["src/a.txt", "docs/progress/T1_*"]}
BLOCK = ('```STUDIO_GATE\n{"suites": "S51", "regression": "subset:ui", "tier": "A", '
         '"rerun": "failed"}\n```\n')
NOT_DONE = '```coordinator-report\n{"status": "NOT DONE", "summary": "gate requested", "next": "gate"}\n```'
DONE = '```coordinator-report\n{"status": "DONE", "summary": "ok"}\n```'

FAKE_PIPELINE = textwrap.dedent('''\
    """Fake studio_calls pipeline: `pipeline --repo R --sprint ID --run-id X ...`; one plan
    entry per run from the JSON list named by FAKE_CALLS_PLAN."""
    import json, os, subprocess, sys, time
    a = sys.argv[1:]
    assert a[0] == "pipeline", a
    repo, sprint, rid = a[a.index("--repo") + 1], a[a.index("--sprint") + 1], a[a.index("--run-id") + 1]
    plan_path = os.environ["FAKE_CALLS_PLAN"]
    steps = json.load(open(plan_path))
    n_path = plan_path + ".n"
    n = int(open(n_path).read()) if os.path.exists(n_path) else 0
    open(n_path, "w").write(str(n + 1))
    step = steps[min(n, len(steps) - 1)]
    open(plan_path + ".args." + str(n), "w").write(json.dumps(a))
    head = subprocess.run(["git", "-C", repo, "rev-parse", "HEAD"], capture_output=True,
                          text=True).stdout.strip()
    gd = os.path.join(repo, ".plan", "tmp", "gate", sprint)
    os.makedirs(gd, exist_ok=True)
    pj = os.path.join(gd, "calls_pipeline.json")
    def save(**kw):
        d = {"run_id": rid, "sprint": sprint, "pid": os.getpid(), "head": head,
             "updated": time.time(), **kw}
        with open(pj + ".tmp", "w") as f:
            json.dump(d, f)
        for _ in range(100):        # the coordinator may be reading it (Windows)
            try:
                os.replace(pj + ".tmp", pj)
                break
            except PermissionError:
                time.sleep(0.05)
    save(phase="calls")
    json.dump({"sprint": sprint, "pid": os.getpid(), "phase": "calls", "progress": "S51 0/3",
               "updated": time.time(), "mode": "calls", "playing": False},
              open(os.path.join(gd, "status.json"), "w"))
    time.sleep(step.get("sleep", 0))
    res = step["result"]
    if res == "ERROR":
        save(phase="done", result="ERROR", stage="calls", error=step.get("error", "boom"))
        sys.exit(2)
    prog = os.path.join(repo, "docs", "progress")
    os.makedirs(prog, exist_ok=True)
    lines = [f"{sprint} scripted Studio run at HEAD {head} (studio_gate calls, run_id {rid}; executor studio_gate)",
             "R1 plan: GateRunner.run(\\"S51,S46\\") -> 6 CALLs (boot 1-2, S51 3-4, S46 5-6)",
             "PRE-PLAY VERIFY (GateRunner.verifyLive): PASS",
             "MATCH tests/S51_check.lua live=a444ba0b head=a444ba0b",
             "VERIFY matched=1/1 mismatched=0 unresolved=0 skipped=0",
             "CALL 1 [vm=server] eval_server_runtime :: boot",
             "BOOT(server) loaded=48 errors=0",
             "PASS: BOOT counts == EXPECTED_BOOT, 0 errors (server - 48 loaded)",
             "CALL 2 [vm=client] eval_client_runtime :: boot",
             "BOOT(client) loaded=13 errors=0",
             "PASS: BOOT counts == EXPECTED_BOOT, 0 errors (client - 13 loaded)"]
    fail = res == "FAIL"
    tally = ["SUITE S51 pass=2 fail=0 expect=2 designedFails=0 VERDICT PASS", "PASS: GATE suite S51",
             ("SUITE S46 pass=1 fail=1 expect=2 designedFails=0 VERDICT FAIL - pass=1 (want 2)" if fail
              else "SUITE S46 pass=2 fail=0 expect=2 designedFails=0 VERDICT PASS"),
             "FAIL: GATE suite S46 - pass=1 (want 2)" if fail else "PASS: GATE suite S46",
             "GATE regression S51+S46 - pass=%d skip=0 fail=%d of 2 suite(s)" % ((1, 1) if fail else (2, 0)),
             "FAIL: GATE regression S51+S46 - 1 suite(s) failing" if fail else "PASS: GATE regression S51+S46"]
    open(os.path.join(prog, f"{sprint}_studio_lines.txt"), "w", newline="\\n").write(
        "\\n".join(lines + ["CALL 5 [vm=client] eval_client_runtime :: S.fog()",
                           "FAIL: fog missing" if fail else "PASS: fog", "PASS: S46 c2"] + tally) + "\\n")
    open(os.path.join(prog, f"{sprint}_gate_verdicts.json"), "w").write(json.dumps(
        {"headSha": head, "sprint": sprint, "tier": "A", "HEAD": True}))
    with open(os.path.join(prog, f"{sprint}_EVIDENCE_RAW.log"), "a", newline="\\n") as f:
        f.write(f"GATE RUN sprint={sprint} tier=A regression=subset:ui suites=[S51] files=[src/a.txt]\\n"
                f"=== GATE HEAD ===\\n{head[:8]}\\nPASS: GATE HEAD {head[:8]}\\n=== GATE FINISH ===\\n"
                f"VERDICT PASS: GATE HEAD\\n" + "\\n".join(lines + tally) + f"\\nGATE {sprint} {res}\\n")
    failures = [{"row": "S46", "verdict": "FAIL", "fresh": True, "calls": [5, 6], "lines": [12, 14],
                 "detail": "SUITE S46 pass=1 fail=1 VERDICT FAIL - pass=1 (want 2)",
                 "fail_lines": ["FAIL: fog missing"]}] if fail else []
    v = {"schema": 1, "sprint": sprint, "head": head, "mode": "calls", "run_id": rid,
         "started": time.time() - 1, "finished": time.time(), "result": res, "error": None,
         "counts": {"rows": 3, "fresh": 2, "carried": 0, "passed": 1 if fail else 2,
                    "failed": 1 if fail else 0, "unknown": 0, "manual": 1},
         "failures": failures, "manual": [{"row": "S17", "players": 2, "calls": [7],
                                           "why": "needs a 2-player playtest (session runs it with multiplayer_playtest)"}],
         "rows": {"S51": {"verdict": "PASS", "fresh": True}, "S46": {"verdict": res, "fresh": True},
                  **step.get("rows", {})},
         "evidence": {"verify_pre": "\\n".join(lines[3:5]), "boot": "\\n".join(lines[6:8] + lines[9:11]),
                      "tally": "\\n".join(tally)},
         "raw_results": {"4": "CAPTURE docs/evidence/T1/frame.png runtime=playtest place=1\\nPASS: A10"},
         "checks": [{"id": "regression.S51", "result": "PASS", "detail": "SUITE S51 pass=2"},
                    {"id": "regression.S07", "result": "PASS",
                     "detail": "CARRIED from 4339f18e61af (no file it covers changed): SUITE S07"},
                    {"id": "regression.S09", "result": "FAIL", "detail": "CARRIED from x: no"},
                    {"id": "regression.verdict", "result": "PASS", "detail": "CARRIED from x"}]
         + step.get("checks", []),
         "summary": [f"GATE {sprint} scripted Studio half {res}"]}
    json.dump(v, open(os.path.join(gd, head[:12] + ".calls.json"), "w"))
    save(phase="done", result=res, stage="done", finish_line=f"GATE {sprint} {res}")
    print(f"PIPELINE {sprint} {res}")
    ''')


# a complete, green host half (v0.181.370: each of its steps must be there)
HOST_OK = {k: True for k in SC._sg().HOST_STEPS}

def agent(ctx):
    p = ctx["prompt"]
    if "Scripted Studio gate: GATE T1 PASS" in p:
        return {"final": "all green\n" + DONE}
    stamp = f"OK {time.time_ns()}"
    return {"writes": {"src/a.txt": stamp}, "commit": "T1: work",
            "final": "committed; requesting the gate\n" + BLOCK + NOT_DONE}


class Recorder(ScriptedClient):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.log = []

    def prompt(self, session_id, text, *, directory, persona, agent) -> None:
        self.log.append((session_id, text))
        super().prompt(session_id, text, directory=directory, persona=persona, agent=agent)


def sc_profile(tmp_path, repo, pipeline, extra=""):
    return write_profile(tmp_path, "game", repo, extra=textwrap.dedent(f'''\
        [studio_calls]
        enabled = true
        tasks = ["T1"]
        pipeline_module = "{str(pipeline).replace(chr(92), '/')}"
        runner_module = "{str(pipeline).replace(chr(92), '/')}"
        ''') + textwrap.dedent(extra))


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("AU_LOCK_DIR", str(tmp_path / "locks"))
    (tmp_path / "locks").mkdir()

    def build(plan, extra="", script=agent, approve=True):
        repo, _ = make_repo(tmp_path, "game", [T1], extra_files={".gitignore": ".plan/\n"})
        pipe = tmp_path / "fake_pipeline.py"
        pipe.write_text(FAKE_PIPELINE)
        pf = tmp_path / "calls_plan.json"
        pf.write_text(json.dumps(plan))
        monkeypatch.setenv("FAKE_CALLS_PLAN", str(pf))
        prof = sc_profile(tmp_path, repo, pipe, extra)
        now = [1_000_000.0]
        client = Recorder(script, project_id="game")
        c = coordinator(tmp_path, [prof], {"game": client}, clock=lambda: now[0])
        if approve:
            c.approve("game", "T1", [], "victor")
        return SimpleNamespace(c=c, client=client, now=now, repo=repo, plan=pf, tmp=tmp_path)
    return build


def task(e):
    return e.c.store.task("game", "T1")


def drive(e, pred, limit=400, step=5.0):
    for _ in range(limit):
        e.c.tick()
        e.now[0] += step
        t = task(e)
        if pred(t):
            return t
        time.sleep(0.02)
    raise AssertionError(f"timed out in {task(e)['state']}: {task(e)['next_action']} blocker={task(e)['blocker']}")


def events(e, kind):
    return e.c.store.q("SELECT * FROM events WHERE kind=? ORDER BY id", (kind,))


def sc(e):
    return task(e)["data"].get("studio_calls") or {}


# ---------------------------------------------------------------- request parsing / profile
def test_parse_request_normalizes_and_refuses_bad_blocks():
    r = SC.parse_request("text\n" + BLOCK + NOT_DONE)
    assert r == {"suites": ["S51"], "regression": "subset:ui", "tier": "A", "rerun": "failed",
                 "files": []}
    two = BLOCK.replace("S51", "S1") + "\n" + BLOCK.replace('"failed"', '"all"')
    assert SC.parse_request(two)["rerun"] == "all"                    # the last block wins
    assert SC.parse_request("no block") is None
    # the one-line form gate.ps1's NEXT prints (SCRIPTED ALTERNATIVE)
    one = SC.parse_request('  ```STUDIO_GATE {"suites": "GF_GATE1,S51", "regression": "full", '
                           '"tier": "A", "rerun": "failed"} ```')
    assert one["suites"] == ["GF_GATE1", "S51"] and one["regression"] == "full"
    for bad, why in (('{"suites": "S1", "nope": 1}', "unknown STUDIO_GATE keys"),
                     ("{not json", "not JSON"), ('{"regression": "none"}', "nothing to run"),
                     ('{"suites": "S1", "rerun": "some"}', "bad rerun"),
                     ('{"suites": "S1", "tier": "Z"}', "bad tier"),
                     ('{"suites": "S1; rm -rf"}', "bad suite ids"),
                     ('{"suites": "S1", "files": "../x.lua"}', "unsafe file paths"),
                     ('{"regression": "full; x"}', "bad regression")):
        assert why in SC.parse_request(f"```STUDIO_GATE\n{bad}\n```")["error"], bad


def test_profile_defaults_off_and_validation(tmp_path):
    repo, _ = make_repo(tmp_path, "game", [T1])
    p = load(str(write_profile(tmp_path, "game", repo)))
    assert p.studio_calls["enabled"] is False and p.studio_calls_task("T1", "A") is False
    p = load(str(write_profile(tmp_path, "game", repo, extra="[studio_calls]\nenabled = true\n")))
    assert p.studio_calls_task("T1", "A") and p.studio_calls_task("T1", "b")
    assert not p.studio_calls_task("T1", "C")                         # tiers default A, B
    p = load(str(write_profile(tmp_path, "game", repo,
                               extra='[studio_calls]\nenabled = true\ntasks = ["GF-GATE1"]\n')))
    assert p.studio_calls_task("GF-GATE1", "C") and not p.studio_calls_task("T1", "A")
    for bad in ('tasks = ["T*"]', 'tiers = ["D"]', "run_budget_minutes = 0", "nope = 1",
                'runner_module = "not a module"'):
        with pytest.raises(ProfileError):
            load(str(write_profile(tmp_path, "game", repo, extra=f"[studio_calls]\n{bad}\n")))


# ---------------------------------------------------------------- the pipeline (in process)
def _pipe_args(repo, **kw):
    d = dict(repo=str(repo), sprint="P1", run_id="rid-1", files="src/a.txt", suites="S51",
             regression="subset:ui", tier="A", rerun="failed", runner="x.y", call_timeout=120,
             group_min=10, budget_min=30, host_timeout_min=30)
    d.update(kw)
    return SimpleNamespace(**d)


def test_pipeline_runs_host_calls_finish_in_order(tmp_path, monkeypatch):
    repo = tmp_path / "au"
    (repo / "docs" / "progress").mkdir(parents=True)
    head = "c" * 40
    seen = []

    def run(cmd, cwd, timeout, env=None):
        seen.append(cmd)
        if cmd[:2] == ["git", "-C"]:
            return 0, head
        if "-Finish" in cmd:
            return 0, "GATE P1 PASS"
        if "calls" in cmd:
            assert env["FOUNDRY_GATE_RUN_ID"] == "rid-1"
            gd = repo / ".plan" / "tmp" / "gate" / "P1"
            gd.mkdir(parents=True, exist_ok=True)
            (gd / f"{head[:12]}.calls.json").write_text(json.dumps(
                {"run_id": "rid-1", "head": head, "result": "PASS", "mode": "calls"}))
            return 0, "CALLS P1 PASS"
        (repo / "docs" / "progress" / "P1_gate_verdicts.json").write_text(json.dumps(
            {"headSha": head, **HOST_OK}))
        (repo / "docs" / "progress" / "P1_gate_expect.json").write_text(json.dumps(
            {"files": {"src/a.txt": "1"}}))
        return 0, "host ok"
    st = SC.run_pipeline(_pipe_args(repo), run=run, log=lambda s: None)
    assert st["result"] == "PASS" and st["finish_line"] == "GATE P1 PASS" and st["phase"] == "done"
    host, calls, fin = seen[1], seen[2], seen[3]
    assert "-File" in host and "tools/gate.ps1" in host and "-Finish" not in host
    assert "-ExecutionPolicy" not in host
    assert host[host.index("-Suites") + 1] == "S51" and host[host.index("-Files") + 1] == "src/a.txt"
    assert calls[calls.index("calls") + 1:calls.index("calls") + 3] == ["--sprint", "P1"]
    assert fin[-3:] == ["-Finish", "-StudioFile", "docs/progress/P1_studio_lines.txt"]
    rec = json.load(open(repo / ".plan" / "tmp" / "gate" / "P1" / SC.PIPELINE_FILE))
    assert rec["result"] == "PASS" and rec["run_id"] == "rid-1"


def test_pipeline_binds_the_test_studio_by_the_client_title_match(tmp_path, monkeypatch):
    """2026-10-30 18:49: with two Studios open the gate could not tell which was TEST; the
    calls stage now gets --place from the Foundry Client's studio.title_match."""
    repo = tmp_path / "au"
    (repo / "docs" / "progress").mkdir(parents=True)
    seen = []

    def run(cmd, cwd, timeout, env=None):
        seen.append(cmd)
        if cmd[:2] == ["git", "-C"]:
            return 0, "e" * 40
        if "calls" in cmd:
            return 1, "boom"
        (repo / "docs" / "progress" / "P1_gate_verdicts.json").write_text(json.dumps(
            {"headSha": "e" * 40, **HOST_OK}))
        (repo / "docs" / "progress" / "P1_gate_expect.json").write_text(json.dumps(
            {"files": {"src/a.txt": "1"}}))
        return 0, "host ok"
    monkeypatch.setattr(SC, "gate_place", lambda: "[TEST]")
    SC.run_pipeline(_pipe_args(repo), run=run, log=lambda s: None)
    calls = seen[2]
    i = calls.index("calls")
    assert calls[i - 2:i] == ["--place", "[TEST]"]
    seen.clear()
    monkeypatch.setattr(SC, "gate_place", lambda: "")
    SC.run_pipeline(_pipe_args(repo), run=run, log=lambda s: None)
    assert "--place" not in seen[2]


def test_pipeline_keeps_a_run_whose_head_moved_by_docs_only_commits(tmp_path, monkeypatch):
    """2026-11-09 VR-MAP2: an operator plans commit landed between the host half and the
    Studio half; the Studio half passed at the new HEAD and the pipeline called it ERROR."""
    repo = tmp_path / "au"
    (repo / "docs" / "progress").mkdir(parents=True)
    old, new = "a" * 40, "b" * 40
    heads = iter([old, new])
    monkeypatch.setattr(SC._sg(), "docs_only_since", lambda r, a, b: (a, b) == (old, new))

    def run(cmd, cwd, timeout, env=None):
        if cmd[:2] == ["git", "-C"]:
            return 0, next(heads)
        if "-Finish" in cmd:
            return 0, "GATE P1 PASS"
        if "calls" in cmd:
            gd = repo / ".plan" / "tmp" / "gate" / "P1"
            gd.mkdir(parents=True, exist_ok=True)
            (gd / f"{new[:12]}.calls.json").write_text(json.dumps(
                {"run_id": "rid-1", "head": new, "result": "PASS", "mode": "calls"}))
            return 0, "CALLS P1 PASS"
        (repo / "docs" / "progress" / "P1_gate_verdicts.json").write_text(json.dumps(
            {"headSha": old, **HOST_OK}))
        (repo / "docs" / "progress" / "P1_gate_expect.json").write_text(json.dumps(
            {"files": {"src/a.txt": "1"}}))
        return 0, "host ok"
    lines = []
    st = SC.run_pipeline(_pipe_args(repo), run=run, log=lines.append)
    assert st["result"] == "PASS" and st["head"] == new and st["head_moved_docs_only"]
    assert any("docs-only commits during the run" in x for x in lines)


def test_pipeline_host_failure_and_calls_error(tmp_path):
    repo = tmp_path / "au"
    (repo / "docs" / "progress").mkdir(parents=True)
    head = "d" * 40

    def host_fail(cmd, cwd, timeout, env=None):
        if cmd[:2] == ["git", "-C"]:
            return 0, head
        (repo / "docs" / "progress" / "P1_gate_verdicts.json").write_text(json.dumps(
            {"headSha": head, **HOST_OK, "lune": False}))
        return 0, "FAIL: GATE lune - see the LUNE line above\nother"
    st = SC.run_pipeline(_pipe_args(repo), run=host_fail, log=lambda s: None)
    assert st["result"] == "FAIL" and st["stage"] == "host"
    assert st["host_fail_lines"] == ["FAIL: GATE lune - see the LUNE line above"]

    def calls_err(cmd, cwd, timeout, env=None):
        if cmd[:2] == ["git", "-C"]:
            return 0, head
        if "calls" in cmd:
            return 2, "CALLS P1 NOT READY: x"
        if "-Finish" in cmd:
            raise AssertionError("-Finish never runs after a tooling ERROR")
        (repo / "docs" / "progress" / "P1_gate_verdicts.json").write_text(json.dumps(
            {"headSha": head, **HOST_OK}))
        (repo / "docs" / "progress" / "P1_gate_expect.json").write_text(json.dumps({"files": {"a": "1"}}))
        return 0, ""
    st = SC.run_pipeline(_pipe_args(repo), run=calls_err, log=lambda s: None)
    assert st["result"] == "ERROR" and st["stage"] == "calls" and "NOT READY" in st["error"]


# ---------------------------------------------------------------- the coordinator flow
def test_session_request_runs_scripted_gate_then_failures_only_prompt(env):
    e = env([{"result": "FAIL", "sleep": 0.6}, {"result": "PASS"}])
    t = drive(e, lambda t: bool(sc(e).get("run")))
    assert t["state"] == S.IMPLEMENTING
    n_prompts = len(e.client.log)
    # while the run is active: no prompt, no re-request, nothing committed by the coordinator
    for _ in range(5):
        e.c.tick()
        e.now[0] += 5
    if sc(e).get("run"):
        assert len(e.client.log) == n_prompts
    t = drive(e, lambda t: len(e.client.log) > n_prompts)
    fail_prompt = e.client.log[-1][1]
    assert "## Scripted Studio gate: GATE T1 FAIL at" in fail_prompt
    assert "- S46 FAIL (CALL 5-6, docs/progress/T1_studio_lines.txt lines 12-14)" in fail_prompt
    assert "    FAIL: fog missing" in fail_prompt
    assert "S51" not in fail_prompt.split("## Scripted Studio gate")[1].split("MANUAL rows")[0]
    assert "MANUAL rows" in fail_prompt and "S17 (CALL 7)" in fail_prompt
    assert "multiplayer_playtest" in fail_prompt
    assert "end your turn with the same STUDIO_GATE block again" in fail_prompt
    assert len(events(e, "studio_calls_started")) == 1
    done = json.loads(events(e, "studio_calls_done")[0]["detail"])
    assert done["result"] == "FAIL" and done["commit"]
    # the coordinator committed the runner's outputs (closeout-exempt docs/progress/T1_*)
    files = git(e.repo, "show", "--name-only", "--format=", done["commit"]).split()
    assert sorted(files) == ["docs/progress/T1_EVIDENCE_RAW.log", "docs/progress/T1_gate_verdicts.json",
                             "docs/progress/T1_studio_lines.txt"]
    # second request: PASS -> one PASS prompt -> the session reports DONE -> VERIFYING
    t = drive(e, lambda t: any("GATE T1 PASS" in x for _, x in e.client.log))
    assert "The gate is green" in e.client.log[-1][1]
    assert len(events(e, "studio_calls_started")) == 2
    t = drive(e, lambda t: t["state"] != S.IMPLEMENTING)
    assert t["state"] in (S.VERIFYING, S.REVIEWING, S.APPROVED, S.CLOSING, S.COMPLETE)
    # the gate binding: only closeout-exempt files changed since the gate's HEAD
    last = sc(e)["last"]
    assert e.c.studio_calls.gate_fresh(e.c.projects["game"], "T1", e.c.projects["game"].ws.head())
    assert last["result"] == "PASS"


def test_tooling_error_blocks_the_task(env):
    e = env([{"result": "ERROR", "error": "tooling: 2 MCP connect/transport failures in a row"}])
    t = drive(e, lambda t: t["state"] == S.BLOCKED)
    assert "2 MCP connect/transport failures" in (t["blocker"] or "")
    assert json.loads(events(e, "studio_calls_error")[0]["detail"])["result"] == "ERROR"
    assert not sc(e).get("run")


def test_timeout_kills_the_pipeline_tree(env):
    e = env([{"result": "PASS", "sleep": 60}])
    drive(e, lambda t: bool(sc(e).get("run")))
    run = sc(e)["run"]
    e.now[0] += run["limit_s"] + 10
    t = drive(e, lambda t: t["state"] == S.BLOCKED, step=0)
    assert "did not finish within" in (t["blocker"] or "")
    from foundry_coordinator.autoheal import pid_alive
    for _ in range(50):
        if not pid_alive(run["pid"]):
            break
        time.sleep(0.1)
    assert not pid_alive(run["pid"])
    assert json.loads(events(e, "studio_calls_stopped")[0]["detail"])["reason"] == "timeout"


def test_cancel_aborts_a_running_pipeline(env):
    e = env([{"result": "PASS", "sleep": 60}])
    drive(e, lambda t: bool(sc(e).get("run")))
    run = sc(e)["run"]
    e.c.cancel("game", "T1", "operator")
    assert task(e)["state"] == S.CANCELLED
    from foundry_coordinator.autoheal import pid_alive
    for _ in range(50):
        if not pid_alive(run["pid"]):
            break
        time.sleep(0.1)
    assert not pid_alive(run["pid"])


def test_disabled_studio_calls_is_todays_flow(env):
    e = env([{"result": "PASS"}], extra="")
    P = e.c.projects["game"]
    P.profile.studio_calls["enabled"] = False                 # the kill switch
    t = drive(e, lambda t: t["state"] != S.IMPLEMENTING or len(e.client.log) > 1, limit=200)
    assert not events(e, "studio_calls_started") and not sc(e).get("run")


def test_session_lock_left_behind_is_released_another_sprints_waits(env):
    e = env([{"result": "PASS"}])
    lock = e.tmp / "locks" / "studio.lock"
    lock.write_text("someone 2026-10-27T10:00:00Z OTHER-1 playtest\n")
    drive(e, lambda t: "studio.lock" in (t["next_action"] or ""), limit=100)
    assert not sc(e).get("run") and sc(e).get("pending")
    lock.write_text("ses_x 2026-10-27T10:00:00Z T1 gate\n")     # this task's own leftover
    drive(e, lambda t: bool(sc(e).get("run")) or bool(sc(e).get("last")), limit=100)
    assert json.loads(events(e, "studio_calls_lock_released")[0]["detail"])["line"].startswith("ses_x")


def test_session_lock_left_behind_is_kept_while_its_match_plays(env):
    """2026-11-13 BOT-1: the session ended its turn with its bot match still playing; the
    gate deleted the session's studio.lock and its playtest failed "Playtest already
    running". While Studio is in Play the lock stays and the run waits."""
    e = env([{"result": "PASS"}])
    playing = [True]
    e.c.projects["game"].adapter.studio_in_play = lambda: playing[0]
    lock = e.tmp / "locks" / "studio.lock"
    lock.write_text("ses_x 2026-11-13T10:00:00Z T1 bot match\n")
    drive(e, lambda t: "playtest is in flight" in (t["next_action"] or ""), limit=100)
    for _ in range(30):                                         # 2.5 more minutes of ticks
        e.c.tick()
        e.now[0] += 5
    assert lock.exists() and sc(e).get("pending") and not sc(e).get("run")
    [ev] = events(e, "studio_lock_kept")                        # once, not every tick
    assert json.loads(ev["detail"])["why"] == "playtest in flight"
    assert not events(e, "studio_calls_lock_released")
    playing[0] = False                                          # the match is over
    drive(e, lambda t: bool(sc(e).get("run")) or bool(sc(e).get("last")), limit=100)
    assert events(e, "studio_calls_lock_released") and not events(e, "studio_lock_keep_cap")


def _no_answer():
    raise RuntimeError("mcp: no answer")


@pytest.mark.parametrize("case", ["edit", "unknown", "raises", "no_probe", "setting_0", "cap"])
def test_session_lock_left_behind_is_released_without_a_playtest_or_at_the_cap(env, case):
    e = env([{"result": "PASS"}])
    P = e.c.projects["game"]
    asked = []
    if case != "no_probe":                                      # the generic adapter has none
        answer = {"edit": lambda: False, "unknown": lambda: None, "raises": _no_answer}
        P.adapter.studio_in_play = lambda: asked.append(1) or answer.get(case, lambda: True)()
    if case in ("setting_0", "cap"):
        P.profile.automation["studio_lock_playtest_keep_minutes"] = 0 if case == "setting_0" else 1
    # this test is about who asks Studio before a lock is released; the self-repair sweep's
    # own question (a playtest nobody owns, v0.181.226) is switched off so it is not counted
    P.profile.automation["self_heal_stale_playtest_minutes"] = 0
    (e.tmp / "locks" / "studio.lock").write_text("ses_x 2026-11-13T10:00:00Z T1 bot match\n")
    drive(e, lambda t: bool(sc(e).get("run")) or bool(sc(e).get("last")), limit=100)
    assert events(e, "studio_calls_lock_released")
    assert len(events(e, "studio_lock_keep_cap")) == (1 if case == "cap" else 0)
    assert len(events(e, "studio_lock_kept")) == (1 if case == "cap" else 0)
    assert bool(asked) == (case not in ("no_probe", "setting_0"))


# ---------------------------------------------------------------- evidence
def test_records_are_verified_with_runtime_identity_and_provenance(env, tmp_path):
    from foundry_coordinator.projects.animaluprising.adapter import AnimalUprisingAdapter
    from tests.coordinator.test_au_review_evidence import _profile
    e = env([{"result": "PASS"}])
    P = e.c.projects["game"]
    au = AnimalUprisingAdapter(_profile(e.repo), str(tmp_path / "au-state"))
    P.adapter.classify_tool_result = au.classify_tool_result
    P.adapter.runtime_identity = au.runtime_identity
    e.c._lc = lambda P, part="": part == "evidence"
    t = drive(e, lambda t: bool(sc(e).get("last")))
    recs = {r["check_id"]: r for r in e.c.ledger.records("game", "T1")}
    assert {"boot:server", "boot:client", "runtime:verify_live", "suite:S51", "suite:S46",
            "gate:T1"} <= set(recs)
    run_id = sc(e)["last"]["run_id"]
    for cid in ("boot:server", "suite:S51", "gate:T1"):
        r = recs[cid]
        assert r["tier"] == "verified" and r["result"] == "PASS" and r["source"] == "coordinator"
        assert r["provenance"]["executor"] == "studio_gate"
        assert r["provenance"]["run_id"] == run_id and len(r["provenance"]["lines_sha256"]) == 64
        assert r["runtime_id"]
    cap = recs["capture:docs/evidence/T1/frame.png"]                # a check's own capture
    assert cap["result"] == "PASS" and cap["runtime_id"] == recs["suite:S51"]["runtime_id"]
    rt = e.c.ledger.runtime("game", recs["suite:S51"]["runtime_id"])
    assert rt and rt["loaded_fp"]                                  # PRE-PLAY verify fingerprint
    assert recs["gate:T1"]["source_revision"] == sc(e)["last"]["head"]
    # a suite the runner CARRIED is recorded at this run's HEAD and runtime (GF-LOOP1:
    # carried suites had no record and the submission refused them every attempt)
    car = recs["suite:S07"]
    assert car["result"] == "PASS" and car["tier"] == "verified"
    assert car["provenance"]["section"] == "carried"
    assert car["source_revision"] == sc(e)["last"]["head"]
    assert car["runtime_id"] == recs["suite:S51"]["runtime_id"]
    assert recs["suite:S51"]["provenance"]["section"] == "tally"      # ran: not re-recorded
    assert "suite:S09" not in recs and "suite:verdict" not in recs


# ---------------------------------------------------------------- CLI (no session)
def test_cli_run_turns_failing_rows_into_findings(env, capsys):
    from foundry_coordinator.cli import _studio_calls_cmd
    e = env([{"result": "FAIL"}])
    out = []
    a = SimpleNamespace(project="game", task="T1", suites="S51", regression="full", tier="",
                        rerun="failed", files="", dry_run=False, poll=0.05)
    rc = _studio_calls_cmd(e.c, a, out=out.append, sleep=lambda s: time.sleep(0.05))
    assert rc == 1, out
    t = task(e)
    assert any("row S46 FAIL (CALL 5-6" in f for f in t["data"]["findings"])
    assert any("row S17 MANUAL" in f for f in t["data"]["findings"])
    assert not e.c.store.holds("game", "T1")                      # Studio released
    args = json.loads(open(str(e.plan) + ".args.0").read())
    assert args[args.index("--regression") + 1] == "full" and args[args.index("--suites") + 1] == "S51"
    assert any("Scripted Studio gate: GATE T1 FAIL" in o for o in out)


def test_cli_dry_run_uses_the_real_runner_without_studio(env):
    from foundry_coordinator.cli import _studio_calls_cmd
    from tests.coordinator.test_studio_gate import INDEX
    e = env([{"result": "PASS"}])
    (e.repo / "tests").mkdir(exist_ok=True)
    (e.repo / "tests" / "RegressionIndex.lua").write_text(INDEX, encoding="utf-8")
    (e.repo / "default.project.json").write_text('{"name": "x", "tree": {}}', encoding="utf-8")
    git(e.repo, "add", "-A")
    git(e.repo, "commit", "-q", "-m", "index")
    P = e.c.projects["game"]
    P.profile.studio_calls["runner_module"] = "foundry_coordinator.projects.animaluprising.studio_gate"
    out = []
    a = SimpleNamespace(project="game", task="T1", suites="", regression="subset:ui", tier="",
                        rerun="failed", files="", dry_run=True, poll=0.05)
    assert _studio_calls_cmd(e.c, a, out=out.append) == 0, out
    assert "ROWS 5 (index rows=7, pinned=5)" in out[-1] and "DRY-RUN T1 OK" in out[-1]
    assert not (e.repo / ".plan").exists()


def test_a_failed_auto_verify_run_sends_the_rows_to_a_session_never_reruns(env):
    """AS-P5 2026-10-28 replay: auto_verify's FAIL tried VERIFYING -> CHANGES_REQUIRED
    without a verification_id; the refused transition left the task VERIFYING, the run's
    output commit made the gate stale and it ran again (9 FAIL runs in 16 minutes)."""
    e = env([{"result": "FAIL"}])
    P = e.c.projects["game"]
    e.c.store.update_task("game", "T1", state="VERIFYING")
    outcome = {"run_id": "r-auto-1", "head": P.ws.head(), "result": "FAIL", "auto": True,
               "failures": [{"row": "S24", "verdict": "FAIL", "calls": "5-6", "lines": []}]}
    e.c.studio_calls._after_verify(P, task(e), outcome)
    t = task(e)
    assert t["state"] == "CHANGES_REQUIRED" and t["data"]["findings"]
    # and a FAIL whose code did not change since is never re-run
    d = dict(sc(e)); d["last"] = outcome
    assert e.c.studio_calls._failed_at_same_code(P, "T1", outcome, P.ws.head())


def test_a_scripted_run_holds_the_main_checkout(env):
    """UI-SKIN2 2026-10-28 replay: AS-P5's gate run wrote docs/progress/AS-P5_* into the main
    checkout while UI-SKIN2 verified there; UI-SKIN2's clean checks failed on them. A run
    takes the checkout lock with Studio/Rojo, so another main sprint waits for it."""
    e = env([{"result": "PASS"}])
    P = e.c.projects["game"]
    locks = e.c.studio_calls._run_locks(P)
    assert set(e.c._workspace_locks(P)) <= set(locks)
    assert set(e.c._session_locks(P)) <= set(locks)


def test_gate_ps1_cmd_drops_files_deleted_at_head(tmp_path):
    import argparse
    import os
    import subprocess as sp
    from foundry_coordinator import studio_calls as SC
    r = str(tmp_path)
    sp.run(["git", "init", "-q", r], check=True)
    os.makedirs(os.path.join(r, "src"))
    for n in ("a.lua", "b.lua"):
        open(os.path.join(r, "src", n), "w").write("x")
    sp.run(["git", "-C", r, "add", "-A"], check=True)
    sp.run(["git", "-C", r, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "1"], check=True)
    os.remove(os.path.join(r, "src", "b.lua"))
    sp.run(["git", "-C", r, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "2"], check=True)
    a = argparse.Namespace(repo=r, sprint="X1", files="src/a.lua,src/b.lua", tier="A",
                           regression="none", suites="")
    cmd = SC.gate_ps1_cmd(a)
    assert cmd[cmd.index("-Files") + 1] == "src/a.lua"


def test_the_runs_own_captures_are_its_outputs(tmp_path):
    """2026-10-29 AS-P5: the runner-taken frame was left uncommitted (clean-tree FAIL)."""
    import json as _j
    from types import SimpleNamespace as NS
    ws = tmp_path / "ws"
    gd = ws / ".plan" / "tmp" / "gate" / "AS-P5"
    gd.mkdir(parents=True)
    (gd / "abcdef012345.calls.json").write_text(_j.dumps({"raw_results": {"captures": "\n".join([
        "CAPTURE docs/evidence/AS-P5/f.png runtime=playtest",
        "PASS: CAPTURE docs/evidence/AS-P5/f.png 1920x1080 written by the runner at CAPTURE_READY",
        "PASS: CAPTURE docs/evidence/OTHER/x.png 1x1",
        "FAIL: CAPTURE docs/evidence/AS-P5/g.png - no PNG"])}}))
    sc = SC.StudioCalls.__new__(SC.StudioCalls)
    P = NS(profile=NS(workspace=str(ws)))
    assert sc._run_captures(P, "AS-P5", {"head": "abcdef0123456789"}) == ["docs/evidence/AS-P5/f.png"]


def test_a_committed_frame_keeps_the_gate_fresh(tmp_path):
    """2026-10-29 AS-P5: each PASS re-committed its frame; the gate went stale and re-ran."""
    import json as _j
    from types import SimpleNamespace as NS
    from foundry_coordinator import studio_calls as SC
    ws = tmp_path / "ws"
    (ws / "docs" / "progress").mkdir(parents=True)
    (ws / "docs" / "progress" / "AS-P5_EVIDENCE_RAW.log").write_text("GATE AS-P5 PASS" + chr(10))
    (ws / "docs" / "progress" / "AS-P5_gate_verdicts.json").write_text(_j.dumps({"headSha": "aaa"}))
    changed = []
    P = NS(profile=NS(workspace=str(ws)),
           ws=NS(is_ancestor=lambda a, b: True, changed_files=lambda a, b: list(changed)))
    sc = SC.StudioCalls.__new__(SC.StudioCalls)
    changed[:] = ["docs/progress/AS-P5_studio_lines.txt", "docs/evidence/AS-P5/proxy/f.png"]
    assert sc.gate_fresh(P, "AS-P5", "bbb")
    changed[:] = ["docs/evidence/AS-P5/f.png", "src/x.lua"]
    assert not sc.gate_fresh(P, "AS-P5", "bbb")
    changed[:] = ["docs/evidence/OTHER/f.png"]
    assert not sc.gate_fresh(P, "AS-P5", "bbb")


def test_an_auto_verify_error_on_unchanged_code_stops_once_never_reruns(env):
    """2026-10-30 MV2-11: the automatic run's tooling ERROR committed its outputs; the new
    HEAD looked like new code and the run repeated 11 times in 6 minutes."""
    from types import SimpleNamespace as NS
    e = env([{"result": "PASS"}])
    P = e.c.projects["game"]
    e.c.store.update_task("game", "T1", state="VERIFYING")
    sc_ = e.c.studio_calls
    last = {"run_id": "r-auto-2", "head": P.ws.head(), "result": "ERROR", "auto": True,
            "error": "tooling: PRE-PLAY verify: UNRESOLVED tests/X_check.lua live=missing"}
    d = sc_._d(P, "T1"); d["last"] = last; sc_._save(P, "T1", d)
    assert sc_._failed_at_same_code(P, "T1", last, P.ws.head(), results=("ERROR",))
    assert not sc_._failed_at_same_code(P, "T1", last, P.ws.head())       # FAIL-only default
    stopped = []
    sc_._tooling = lambda P_, t_, o, r, why: stopped.append(why)
    sc_.on = lambda *a, **k: True
    sc_._tier = lambda *a, **k: "A"
    sc_.gate_fresh = lambda *a, **k: False
    P.profile.studio_calls["auto_verify"] = True
    started = []
    sc_._start = lambda *a, **k: started.append(1)
    assert sc_.verify_hold(P, task(e), NS(task_id="T1"), P.ws.head()) is True
    assert stopped and "live=missing" in stopped[0] and not started


def test_gate_files_put_studio_loaded_sources_before_asset_exports():
    """2026-10-30 19:08 MV2-11: base..HEAD held 1381 paths, mostly other sprints' merged
    .fbx exports; capped at 200 in sort order they were all exports, so PRE-PLAY had nothing
    Studio-loaded to verify and the gate looped as a stale-Rojo stop."""
    exports = [f"assets/exports/EN-{i:04d}_Run.fbx" for i in range(1300)]
    lua = ["src/server/MatchService.lua", "tests/MV2_11_check.lua"]
    ws = SimpleNamespace(changed_files=lambda base, head: exports + ["docs/x.md", "default.project.json"] + lua)
    P = SimpleNamespace(ws=ws)
    sc = SC.StudioCalls.__new__(SC.StudioCalls)
    got = sc._files(P, {"task_id": "MV2-11", "data": {"task_base": "b" * 40}}, "h" * 40)
    assert len(got) == SC.MAX_GATE_FILES
    assert got[:3] == lua + ["default.project.json"]
    assert "docs/x.md" not in got and got[3].endswith(".fbx")
    assert sc._files(P, {"task_id": "X", "data": {}}, "h" * 40) == SC.DEFAULT_FILES


def test_gate_files_without_a_luau_file_add_the_default_pair():
    """2026-11-03 PT-3: its only in-scope changes were four concept PNGs; PRE-PLAY had no
    Luau file to hash and the run stopped as stale Rojo (an auto-heal that cannot help)."""
    pngs = [f"assets/source/incoming/maps/MAP-{i}.png" for i in range(4)]
    ws = SimpleNamespace(changed_files=lambda base, head: pngs + ["docs/progress/PT-3_x.md"])
    P = SimpleNamespace(ws=ws)
    sc = SC.StudioCalls.__new__(SC.StudioCalls)
    got = sc._files(P, {"task_id": "PT-3", "data": {"task_base": "b" * 40}}, "h" * 40)
    assert got == SC.DEFAULT_FILES + pngs
    # a Luau file among them: the list is left as it was
    ws.changed_files = lambda base, head: pngs + ["src/server/A.lua"]
    assert sc._files(P, {"task_id": "PT-3", "data": {"task_base": "b" * 40}}, "h" * 40) \
        == ["src/server/A.lua"] + pngs


def test_gate_files_keep_only_the_tasks_own_scope_when_another_sprint_committed_in_between():
    """2026-11-01 MV2-CL1: AS-P8 committed 150 assets/exports paths in the main checkout between
    MV2-CL1's sessions; the gate tested them and MV2-CL1 stopped on another sprint's files."""
    mine = ["src/server/Services/MapService.lua", "tests/S03_check.lua", "src/shared/Config/Bosses.lua"]
    theirs = [f"assets/exports/rigs/Bat_{i}.clip.json" for i in range(150)]
    ws = SimpleNamespace(changed_files=lambda base, head: theirs + mine + ["docs/progress/x.md"])
    spec = SimpleNamespace(scope=["src/server/Services/MapService.lua", "tests/S*_check.lua",
                                  "src/shared/Config/"])
    P = SimpleNamespace(ws=ws, adapter=SimpleNamespace(describe=lambda tid: spec))
    sc = SC.StudioCalls.__new__(SC.StudioCalls)
    got = sc._files(P, {"task_id": "MV2-CL1", "data": {"task_base": "b" * 40}}, "h" * 40)
    assert sorted(got) == sorted(mine)
    # nothing of the task's own in the range: the default pair, as before
    spec.scope = ["src/client/Nothing.lua"]
    assert sc._files(P, {"task_id": "MV2-CL1", "data": {"task_base": "b" * 40}}, "h" * 40)         == SC.DEFAULT_FILES
    # an adapter that cannot describe the task keeps the old behaviour (every changed file)
    P.adapter = SimpleNamespace(describe=lambda tid: (_ for _ in ()).throw(KeyError(tid)))
    assert len(sc._files(P, {"task_id": "MV2-CL1", "data": {"task_base": "b" * 40}}, "h" * 40))         == len(theirs) + len(mine)


def test_default_request_drops_suite_ids_the_regression_index_does_not_have(tmp_path):
    """2026-10-31 as-d19: a plan's merge-owed Studio checks were labelled S1-S4; the merge
    batch asked gate.ps1 for those suites and the host half failed '-Suites S1 has no index
    row'. Only RegressionIndex row ids are suites."""
    from types import SimpleNamespace
    ws = tmp_path / "au"
    (ws / "tests").mkdir(parents=True)
    (ws / "docs" / "progress").mkdir(parents=True)
    (ws / "tests" / "RegressionIndex.lua").write_text(
        'return { { id = "S17", file = "S17_check" }, { id = "AS_D19", file = "x" } }',
        encoding="utf-8")
    checks = [{"check_id": "suite:S1"}, {"check_id": "suite:S2"}, {"check_id": "suite:S17"}]
    P = SimpleNamespace(profile=SimpleNamespace(workspace=str(ws)),
                        adapter=SimpleNamespace(required_checks=lambda spec, phase: checks))
    sc = SC.StudioCalls.__new__(SC.StudioCalls)
    sc._tier = lambda P, tid, spec=None: "C"
    assert sc.default_request(P, "AS-D19", object())["suites"] == ["S17"]
    checks[:] = [{"check_id": "suite:S1"}, {"check_id": "suite:S4"}]
    assert sc.default_request(P, "AS-D19", object()) is None       # -> the shared regression
    (ws / "docs" / "progress" / "AS-D19_EVIDENCE_RAW.log").write_text(
        "GATE RUN sprint=AS-D19 tier=C regression=none suites=[S1,S3,S17]\n", encoding="utf-8")
    assert sc.default_request(P, "AS-D19", object())["suites"] == ["S17"]


def test_default_request_keeps_every_required_suite_after_a_one_suite_rerun(tmp_path):
    """2026-10-31 MV2-11: the last host half re-ran S17 only; each automatic re-gate copied it
    and S46 (required, staled by newer code) never got a fresh record."""
    from types import SimpleNamespace
    ws = tmp_path / "au"
    (ws / "tests").mkdir(parents=True)
    (ws / "docs" / "progress").mkdir(parents=True)
    (ws / "tests" / "RegressionIndex.lua").write_text(
        'return { { id = "S17" }, { id = "S46" }, { id = "MV2_11" } }', encoding="utf-8")
    checks = [{"check_id": "suite:S17"}, {"check_id": "suite:S46"}, {"check_id": "suite:MV2_11"}]
    P = SimpleNamespace(profile=SimpleNamespace(workspace=str(ws)),
                        adapter=SimpleNamespace(required_checks=lambda spec, phase: checks))
    sc = SC.StudioCalls.__new__(SC.StudioCalls)
    sc._tier = lambda P, tid, spec=None: "A"
    (ws / "docs" / "progress" / "MV2-11_EVIDENCE_RAW.log").write_text(
        "GATE RUN sprint=MV2-11 tier=A regression=subset:map suites=[S17]\n", encoding="utf-8")
    req = sc.default_request(P, "MV2-11", object())
    assert req["suites"] == ["S17", "S46", "MV2_11"] and req["regression"] == "subset:map"


def test_an_automatic_request_never_copies_tier_c(tmp_path):
    """2026-11-02 vfx-2: AS-V08's last host half was tier C ("no src/tests change since the
    previous commit"); the track merge's Studio batch copied it and failed 'GATE no code' on
    the integrated master, and the Lead reopened the finished VFX sprints. An automatic run
    (re-gate on new code, merge batch) always follows new code: tier C becomes A."""
    from types import SimpleNamespace
    ws = tmp_path / "au"
    (ws / "tests").mkdir(parents=True)
    (ws / "docs" / "progress").mkdir(parents=True)
    (ws / "tests" / "RegressionIndex.lua").write_text(
        'return { { id = "AS_V00" }, { id = "S17" } }', encoding="utf-8")
    checks = [{"check_id": "suite:AS_V00"}]
    P = SimpleNamespace(profile=SimpleNamespace(workspace=str(ws)),
                        adapter=SimpleNamespace(required_checks=lambda spec, phase: checks))
    sc = SC.StudioCalls.__new__(SC.StudioCalls)
    sc._tier = lambda P, tid, spec=None: "C"
    assert sc.default_request(P, "AS-V08", object())["tier"] == "A"       # own suites
    (ws / "docs" / "progress" / "AS-V08_EVIDENCE_RAW.log").write_text(
        "GATE RUN sprint=AS-V08 tier=C regression=none suites=[AS_V00]\n", encoding="utf-8")
    assert sc.default_request(P, "AS-V08", object())["tier"] == "A"       # copied last run
    (ws / "docs" / "progress" / "AS-V08_EVIDENCE_RAW.log").write_text(
        "GATE RUN sprint=AS-V08 tier=b regression=none suites=[AS_V00]\n", encoding="utf-8")
    assert sc.default_request(P, "AS-V08", object())["tier"] == "B"       # others kept
    assert SC.code_tier("") == "A" and SC.code_tier("c") == "A"


# ---------------------------------------------------------------- BOT_MATCHES (2026-11-13)
BOTS = ('```BOT_MATCHES\n{"runs": [{"label": "C1", "persona": "Builder", "players": 1, '
        '"length": "Full", "seed": 7, "speedup": 4, "stopAtWave": 3}, {"label": "C2", '
        '"persona": "Builder", "players": 4, "length": "Skirmish", "noClient": true}]}\n```\n')

FAKE_BOTS = textwrap.dedent('''\
    """Fake studio_calls bots step: `bots --repo R --sprint ID --run-id X --runs B64 ...`.
    The first report is written where the workstation runner writes it, the others only
    into the gate folder (what a slot's copy-back brings home)."""
    import base64, json, os, sys, time
    a = sys.argv[1:]
    assert a[0] == "bots", a
    arg = lambda k: a[a.index(k) + 1]
    repo, sprint, rid = arg("--repo"), arg("--sprint"), arg("--run-id")
    runs = json.loads(base64.urlsafe_b64decode(arg("--runs")))
    step = json.load(open(os.environ["FAKE_CALLS_PLAN"]))[0]
    open(os.environ["FAKE_CALLS_PLAN"] + ".args.0", "w").write(json.dumps(a))
    gd = os.path.join(repo, ".plan", "tmp", "gate", sprint)
    prog = os.path.join(repo, "docs", "progress")
    for d in (os.path.join(gd, "bot_reports"), os.path.join(prog, "PT_REPORTS")):
        os.makedirs(d, exist_ok=True)
    def put(name, d):
        with open(os.path.join(gd, name + ".tmp"), "w") as f:
            json.dump(d, f)
        for _ in range(100):        # the coordinator may be reading it (Windows)
            try:
                os.replace(os.path.join(gd, name + ".tmp"), os.path.join(gd, name))
                break
            except PermissionError:
                time.sleep(0.05)
    pipe = {"run_id": rid, "sprint": sprint, "pid": os.getpid(), "kind": "bots"}
    put("calls_pipeline.json", {**pipe, "phase": "bots", "updated": time.time()})
    put("status.json", {"sprint": sprint, "pid": os.getpid(), "phase": "match", "mode": "bots",
                        "progress": "1/2 C1: PT1 STATUS x Combat wave=1", "playing": True,
                        "updated": time.time() - step.get("status_age", 0)})
    time.sleep(step.get("sleep", 0))
    res = step["result"]
    if res == "ERROR":
        put("calls_pipeline.json", {**pipe, "phase": "done", "result": "ERROR", "stage": "bots",
                                    "error": step.get("error", "boom")})
        sys.exit(2)
    done = []
    for i, r in enumerate(runs):
        name = "20261113-101010_" + r["label"] + ".md"
        late = res == "FAIL" and i == len(runs) - 1
        if not late:
            where = os.path.join(prog, "PT_REPORTS") if i == 0 else os.path.join(gd, "bot_reports")
            open(os.path.join(where, name), "w").write("# PT report " + r["label"] + "\\n")
        done.append({"label": r["label"], "result": "TIMEOUT" if late else "Defeat",
                     "waves": None if late else 2, "match_s": None if late else 419.69,
                     "wall_min": 1.5, "report": "" if late else "docs/progress/PT_REPORTS/" + name,
                     "reason": "not finished after 75 min, stopped" if late else ""})
    with open(os.path.join(prog, sprint + "_bot_matches.txt"), "a", newline="\\n") as f:
        f.write("BOT MATCHES " + sprint + " " + res + "\\n")
    put("bots_result.json", {"schema": 1, "sprint": sprint, "mode": "bots", "run_id": rid,
                             "result": res, "error": None, "runs": done})
    put("calls_pipeline.json", {**pipe, "phase": "done", "result": res, "stage": "bots"})
    ''')


def bots_agent(ctx):
    if "Scripted bot matches: BOT MATCHES T1" in ctx["prompt"]:
        return {"final": "read the reports\n" + DONE}
    return {"writes": {"src/a.txt": f"OK {time.time_ns()}"}, "commit": "T1: work",
            "final": "asking for the matches\n" + BOTS + NOT_DONE}


def bots_env(env, plan, script=bots_agent):
    e = env(plan, script=script)
    (e.tmp / "fake_pipeline.py").write_text(FAKE_BOTS)
    return e


def test_parse_bot_request_normalizes_and_refuses_bad_blocks():
    r = SC.parse_bot_request("text\n" + BOTS + NOT_DONE)
    assert r["kind"] == "bots" and [x["label"] for x in r["runs"]] == ["C1", "C2"]
    assert r["runs"][1] == {"label": "C2", "persona": "Builder", "players": 4,
                            "length": "Skirmish", "noClient": True}
    assert r["run_minutes"] == 0 and r["block_minutes"] == 0 and r["files"] == []
    assert SC.parse_bot_request("no block here, only the word BOT_MATCHES") is None
    ok = '"runs": [{"persona": "Builder", "length": "Full"}]'
    for body, word in (('{"runs": []}', "non-empty"), ("[1]", "JSON object"), ("{nope", "not JSON"),
                       ("{" + ok + ', "budget": 5}', "unknown BOT_MATCHES keys ['budget']"),
                       ('{"runs": [{"persona": "Builder", "length": "Full", "wave": 3}]}',
                        "unknown keys ['wave']"),
                       ('{"runs": [{"persona": "Builder"}]}', "give length"),
                       ("{" + ok + ', "runMinutes": "75"}', "bad runMinutes"),
                       ("{" + ok + ', "blockMinutes": 99999}', "bad blockMinutes"),
                       ("{" + ok + ', "files": "../x.lua"}', "unsafe file paths")):
        got = SC.parse_bot_request(f"```BOT_MATCHES\n{body}\n```")
        assert got["kind"] == "bots" and word in got["error"], (body, got)
    r = SC.parse_bot_request("```BOT_MATCHES\n{" + ok + ', "runMinutes": 30, "files": "src/a.lua"}\n```')
    assert r["run_minutes"] == 30 and r["files"] == ["src/a.lua"]
    assert r["runs"][0]["label"] == "Builderx1"


def test_a_bot_matches_request_runs_detached_and_comes_back_as_one_prompt(env):
    e = bots_env(env, [{"result": "FAIL", "sleep": 0.6}])
    t = drive(e, lambda t: bool(sc(e).get("run")))
    assert t["state"] == S.IMPLEMENTING and "bot matches" in (t["next_action"] or "")
    run = sc(e)["run"]
    assert "-bots-" in run["run_id"] and run["limit_s"] == (2 * 85 + 15) * 60
    n_prompts = len(e.client.log)
    drive(e, lambda t: len(e.client.log) > n_prompts)                # no prompt before the end
    text = e.client.log[-1][1]
    assert "## Scripted bot matches: BOT MATCHES T1 FAIL at" in text
    assert "- C1 Defeat: waves 2, match 419.69 s, 1.5 min wall, report " \
           "docs/progress/PT_REPORTS/20261113-101010_C1.md" in text
    assert "- C2 TIMEOUT: waves -, match - s, 1.5 min wall (not finished after 75 min, stopped)" in text
    assert "docs/progress/T1_bot_matches.txt" in text and "# PT report" not in text
    # what the runner was asked for: the normalized runs, the budgets from [studio_calls]
    args = json.loads(open(str(e.plan) + ".args.0").read())
    import base64
    assert json.loads(base64.urlsafe_b64decode(args[args.index("--runs") + 1])) == \
        SC.parse_bot_request(BOTS)["runs"]
    assert args[args.index("--run-min") + 1] == "75" and args[args.index("--block-min") + 1] == "170"
    started = json.loads(events(e, "studio_calls_started")[0]["detail"])
    assert started["request"]["runs"] == ["C1", "C2"]
    done = json.loads(events(e, "bot_matches_done")[0]["detail"])
    assert done["result"] == "FAIL" and done["runs"] == ["C1 Defeat", "C2 TIMEOUT"] and done["commit"]
    files = git(e.repo, "show", "--name-only", "--format=", done["commit"]).split()
    assert sorted(files) == ["docs/progress/PT_REPORTS/20261113-101010_C1.md",
                             "docs/progress/T1_bot_matches.txt"]
    # a gate outcome is never touched by a block, and nothing is left running
    assert sc(e)["last_bots"]["result"] == "FAIL" and "last" not in sc(e) and not sc(e).get("run")
    assert not events(e, "studio_calls_done")


def test_a_slot_runs_report_copy_is_put_where_the_plan_expects_it(env):
    e = bots_env(env, [{"result": "PASS"}])
    drive(e, lambda t: bool(events(e, "bot_matches_done")))
    done = json.loads(events(e, "bot_matches_done")[0]["detail"])
    files = git(e.repo, "show", "--name-only", "--format=", done["commit"]).split()
    assert "docs/progress/PT_REPORTS/20261113-101010_C2.md" in files   # only the gate folder had it
    assert (e.repo / "docs" / "progress" / "PT_REPORTS" / "20261113-101010_C2.md").read_text() \
        == "# PT report C2\n"
    assert "committed them and the reports" in e.client.log[-1][1]
    # the same argv is wrapped for a Studio slot exactly as a gate's is
    from foundry_coordinator import slots as SL
    P = e.c.projects["game"]
    slot = {**SL.DEFAULTS, "container": "studio-slot-1"}
    e.c.studio_calls._slot = lambda P_: slot
    req = SC.parse_bot_request(BOTS)
    cmd = e.c.studio_calls._command(P, "T1", req, [], "rid-1", "A", "abc123")
    assert cmd[1:4] == ["-m", "foundry_coordinator.slots", "run"]
    inner = cmd[cmd.index("--") + 1:]
    assert inner[0] == "bots" and inner[inner.index("--repo") + 1] == P.profile.workspace
    assert SL.slot_pipeline_args(inner, slot["repo"])[inner.index("--repo") + 1] == slot["repo"]


def test_a_refused_bot_block_and_a_tooling_error(env):
    def confused(ctx):
        if "BOT_MATCHES block was refused" in ctx["prompt"]:
            return {"final": "fixed\n" + BOTS + NOT_DONE}
        return {"final": "```BOT_MATCHES\n{\"runs\": [{\"persona\": \"Builder\", \"wave\": 3}]}\n```\n"
                         + NOT_DONE}
    e = bots_env(env, [{"result": "ERROR", "error": "tooling: Studio is in Play"}], script=confused)
    drive(e, lambda t: any("BOT_MATCHES block was refused" in x for _, x in e.client.log))
    refusal = next(x for _, x in e.client.log if "BOT_MATCHES block was refused" in x)
    assert "unknown keys ['wave']" in refusal and '"length": "Full"' in refusal   # the example
    assert not events(e, "studio_calls_started")
    t = drive(e, lambda t: t["state"] == S.BLOCKED)
    assert "scripted bot matches: tooling: Studio is in Play" in (t["blocker"] or "")
    assert json.loads(events(e, "bot_matches_error")[0]["detail"])["result"] == "ERROR"
    assert not e.c.store.holds("game", "T1")


def test_a_bot_block_stopped_by_files_goes_to_the_one_who_can_fix_them(env):
    """v0.181.370: both became a Lead case. The sprint's own file: its session is told."""
    stop = ("tooling: UNCOMMITTED: the working tree has changes HEAD does not, and Studio shows them: "
            "M {}. Commit the ones that are this sprint's work, then request the gate again")
    e = bots_env(env, [{"result": "ERROR", "error": stop.format("src/a.txt")}])
    P = e.c.projects["game"]
    real = P.adapter.describe
    P.adapter.describe = lambda tid: dataclasses.replace(real(tid), scope=["src/a.txt"])
    drive(e, lambda t: any("The scripted bot matches did not run: UNCOMMITTED" in x for _, x in e.client.log))
    assert task(e)["state"] != S.BLOCKED


def test_a_bot_block_stopped_by_someone_elses_files_is_the_owners(env):
    stop = ("tooling: UNCOMMITTED: the working tree has changes HEAD does not, and Studio shows them: "
            "M src/other.txt. Commit the ones that are this sprint's work, then request the gate again")
    e = bots_env(env, [{"result": "ERROR", "error": stop}])
    P = e.c.projects["game"]
    real = P.adapter.describe
    P.adapter.describe = lambda tid: dataclasses.replace(real(tid), scope=["src/a.txt"])
    t = drive(e, lambda t: t["state"] == S.BLOCKED)
    assert "UNCOMMITTED, not this sprint's: " in t["blocker"] and "src/other.txt" in t["blocker"]


def test_a_block_that_polls_is_never_stale_and_one_that_hangs_is_stopped(env):
    """2026-11-13: `regression=full` died at the 6-minute stale-status watchdog because the
    runner planned for longer than that without a status update. A bots runner rewrites
    status.json at every Status() poll: a 45-minute match is quiet, a hung runner is not."""
    e = bots_env(env, [{"result": "PASS", "sleep": 60}])
    drive(e, lambda t: bool(sc(e).get("run")))
    status = e.repo / ".plan" / "tmp" / "gate" / "T1" / "status.json"
    for _ in range(100):
        if status.exists():
            break
        time.sleep(0.1)
    for _ in range(9):                                          # 45 simulated minutes
        st = json.loads(status.read_text())
        status.write_text(json.dumps({**st, "updated": time.time()}))     # the runner's poll
        e.now[0] += 300
        e.c.tick()
    assert sc(e).get("run") and not events(e, "studio_calls_stopped")
    assert "bots / match 1/2 C1" in task(e)["next_action"]
    st = json.loads(status.read_text())
    status.write_text(json.dumps({**st, "updated": time.time() - 7 * 60}))  # no poll for 7 min
    t = drive(e, lambda t: t["state"] == S.BLOCKED, step=0)
    assert "no CALL progress for 6 min" in (t["blocker"] or "") and "bot matches" in t["blocker"]
    assert json.loads(events(e, "studio_calls_stopped")[0]["detail"])["reason"] == "stale"


def test_bot_budgets_come_from_the_request_and_the_setting_caps_a_block(env):
    e = env([{"result": "PASS"}])
    P, scx = e.c.projects["game"], e.c.studio_calls
    req = SC.parse_bot_request(BOTS)
    assert scx._bot_budgets(P, req) == (75.0, 170.0)
    assert scx._bot_budgets(P, {**req, "run_minutes": 30}) == (30.0, 80.0)
    assert scx._bot_budgets(P, {**req, "block_minutes": 900}) == (75.0, 600.0)
    P.profile.studio_calls["bot_run_budget_minutes"] = 20
    P.profile.studio_calls["bot_block_budget_minutes"] = 50
    assert scx._bot_budgets(P, req) == (20.0, 50.0)
    assert scx._limit_s(P, req) == (50 + 15) * 60


# ---------------------------------------------------------------- item 24
def test_workstation_lune_cache_needs_both_switches_and_is_one_directory_per_project(tmp_path):
    prof = SimpleNamespace(id="game", studio_calls={"shared_lune_cache": False})
    d0 = SC.defaults()
    assert d0["shared_lune_cache"] is False and d0["shared_lune_cache_workstation"] is False
    assert d0["gate_preflight"] is False
    assert SC.shared_lune_env(prof, str(tmp_path)) == {}
    prof.studio_calls["shared_lune_cache"] = True            # slot switch alone: workstation untouched
    assert SC.shared_lune_env(prof, str(tmp_path)) == {}
    prof.studio_calls = {"shared_lune_cache_workstation": True}
    assert SC.shared_lune_env(prof, str(tmp_path)) == {}
    prof.studio_calls = {"shared_lune_cache": True, "shared_lune_cache_workstation": 1}
    assert SC.shared_lune_env(prof, str(tmp_path)) == {}
    prof.studio_calls = {"shared_lune_cache": True, "shared_lune_cache_workstation": True}
    got = SC.shared_lune_env(prof, str(tmp_path))
    d = got["AU_LUNE_CACHE_DIR"]
    assert os.path.isabs(d) and os.path.isdir(d) and d.startswith(str(tmp_path))
    assert SC.shared_lune_env(prof, str(tmp_path)) == got            # the same dir every time
    assert SC.shared_lune_env(prof, "") == {}


def test_the_switches_are_validated_booleans(tmp_path):
    repo, _ = make_repo(tmp_path, "game", [T1])
    p = load(str(write_profile(tmp_path, "game", repo,
                               extra="[studio_calls]\nshared_lune_cache = true\nshared_lune_cache_workstation = true\n"
                                     "gate_preflight = true\n")))
    assert p.studio_calls["shared_lune_cache"] is True and p.studio_calls["gate_preflight"] is True
    assert p.studio_calls["shared_lune_cache_workstation"] is True
    with pytest.raises(ProfileError):
        load(str(write_profile(tmp_path, "game", repo, extra="[studio_calls]\nshared_lune_cache = 1\n")))


@pytest.mark.parametrize("extra,on", [
    ("shared_lune_cache = true\nshared_lune_cache_workstation = true\n", True),
    ("shared_lune_cache = true\n", False), ("shared_lune_cache_workstation = true\n", False),
    ("", False)])
def test_the_gate_process_gets_the_shared_cache_variable_only_with_both_switches(env, extra, on):
    e = env([{"result": "PASS"}], extra=extra)
    seen = []
    calls = e.c.studio_calls
    orig = calls._spawn

    def spy(cmd, log, run_id, extra_env=None, **k):
        seen.append(extra_env)
        return orig(cmd, log, run_id, extra_env, **k)
    calls._spawn = spy
    drive(e, lambda t: bool(sc(e).get("run")))
    if on:
        want = os.path.join(os.path.abspath(e.c.state_dir), "lune_spec_cache", "game")
        assert seen[0] == {"AU_LUNE_CACHE_DIR": want} and os.path.isdir(want)
    else:
        assert not seen[0]


def test_spawn_merges_the_cache_variable_over_the_inherited_environment(tmp_path, monkeypatch):
    """run_step passes env=None down to gate.ps1, which starts lune with Start-Process (it
    inherits), so what _spawn puts in the pipeline's environment reaches run.luau."""
    got = {}

    class Proc:
        pid = 1
    monkeypatch.setattr(SC.subprocess, "Popen", lambda cmd, **kw: got.update(kw) or Proc())
    SC.StudioCalls.__new__(SC.StudioCalls)._spawn(["x"], str(tmp_path / "l.log"), "rid",
                                                 {"AU_LUNE_CACHE_DIR": "D:/c"})
    assert got["env"]["AU_LUNE_CACHE_DIR"] == "D:/c" and got["env"]["FOUNDRY_GATE_RUN_ID"] == "rid"


def test_preflight_refuses_to_spawn_and_retries_without_a_verdict_or_an_attempt(env, monkeypatch):
    e = env([{"result": "PASS"}], extra="gate_preflight = true\n")
    answers = [("no_studio", "no Studio with the TEST place is connected (open: none)")]
    asked = []
    monkeypatch.setattr(SC._sg(), "studio_preflight",
                        lambda place="", timeout=8.0: asked.append(1) or answers[0])
    stops = []
    monkeypatch.setattr(SC.StudioCalls, "_stop_playtest", lambda self, P, tid: stops.append(tid))
    for _ in range(40):
        e.c.tick()
        e.now[0] += 1.0
        if events(e, "studio_calls_preflight_wait"):
            break
    assert events(e, "studio_calls_preflight_wait")
    d = sc(e)
    assert not d.get("run") and not d.get("runs") and not d.get("last") and d.get("pending")
    assert not events(e, "studio_calls_started") and not events(e, "studio_calls_error")
    n = len(asked)
    e.c.tick()                                  # inside the retry interval: not asked again
    assert len(asked) == n
    # a playtest left running is stopped, then the gate waits
    answers[0] = ("play", "a playtest is still running in Studio")
    e.now[0] += SC.PREFLIGHT_EVERY_S + 1
    e.c.tick()
    assert stops == ["T1"] and not sc(e).get("run")
    # Studio is ready: the same pending request starts on a later tick
    answers[0] = ("ok", "")
    e.now[0] += SC.PREFLIGHT_EVERY_S + 1
    drive(e, lambda t: bool(sc(e).get("run")))
    assert len(events(e, "studio_calls_started")) == 1


def test_preflight_gives_up_after_the_cap(env, monkeypatch):
    e = env([{"result": "PASS"}], extra="gate_preflight = true\n")
    monkeypatch.setattr(SC._sg(), "studio_preflight",
                        lambda place="", timeout=8.0: ("no_studio", "none connected"))
    for _ in range(40):
        e.c.tick()
        e.now[0] += 1.0
        if events(e, "studio_calls_preflight_wait"):
            break
    assert events(e, "studio_calls_preflight_wait") and not sc(e).get("run")
    e.now[0] += SC.PREFLIGHT_MAX_WAIT_S + 1
    drive(e, lambda t: bool(sc(e).get("run")))
    assert events(e, "studio_calls_preflight_gave_up")


def test_preflight_is_never_asked_while_the_switch_is_off(env, monkeypatch):
    # v0.181.294: the probe used to raise AssertionError, but _preflight catches every
    # exception as "unknown" (= start the gate), so the test could never fail. Record
    # the calls instead.
    e = env([{"result": "PASS"}])
    asked = []
    monkeypatch.setattr(SC._sg(), "studio_preflight",
                        lambda *a, **k: asked.append(a) or ("ok", ""))
    drive(e, lambda t: bool(sc(e).get("run")))
    assert asked == []


# ---------------------------------------------------------------- a slot is given back after a run

def test_the_slot_is_given_back_when_a_run_a_session_asked_for_is_over(env, monkeypatch):
    from foundry_coordinator import slots as SL
    slot = {**SL.DEFAULTS, "id": "slot-1", "container": "studio-slot-1"}
    lock = SL.lock_name(slot)
    e = env([{"result": "FAIL", "sleep": 0.3}, {"result": "PASS"}])
    P, calls = e.c.projects["game"], e.c.studio_calls
    t = drive(e, lambda t: bool(sc(e).get("run")))               # the run is under way (on the workstation here)
    run = dict(sc(e)["run"])
    # the same run, seen as a slot's: the sprint holds the slot's lock while it runs
    monkeypatch.setattr(calls, "_slot", lambda P_: slot)
    assert not e.c._acquire(P, t, [lock])                        # taken (a true answer means: wait)
    assert lock in e.c.store.holds("game", "T1")
    monkeypatch.setattr(calls, "_run_captures", lambda P_, tid, r: [])
    assert calls._free_idle_slot(P, t, run) is True
    assert lock not in e.c.store.holds("game", "T1")
    [ev] = events(e, "slot_released_after_run")
    assert json.loads(ev["detail"]) == {"slot": lock, "run_id": run["run_id"]}
    # the lock is gone already (the session ended meanwhile, or it was given back before):
    # nothing breaks and nothing is said twice
    assert calls._free_idle_slot(P, t, run) is False
    assert len(events(e, "slot_released_after_run")) == 1
    # the sprint's next run asks for the slot again, as any run does
    assert lock in calls._run_locks(P)


def test_a_run_that_took_frames_keeps_its_slot(env, monkeypatch):
    from foundry_coordinator import slots as SL
    slot = {**SL.DEFAULTS, "id": "slot-1", "container": "studio-slot-1"}
    lock = SL.lock_name(slot)
    e = env([{"result": "PASS", "sleep": 0.3}])
    P, calls = e.c.projects["game"], e.c.studio_calls
    t = drive(e, lambda t: bool(sc(e).get("run")))
    run = dict(sc(e)["run"])
    monkeypatch.setattr(calls, "_slot", lambda P_: slot)
    e.c._acquire(P, t, [lock])
    monkeypatch.setattr(calls, "_run_captures", lambda P_, tid, r: ["docs/evidence/T1/shot.png"])
    assert calls._free_idle_slot(P, t, run) is False
    assert lock in e.c.store.holds("game", "T1") and not events(e, "slot_released_after_run")


def test_on_the_workstation_nothing_is_given_back_and_a_fault_is_never_the_runs(env, monkeypatch):
    e = env([{"result": "PASS", "sleep": 0.3}])
    P, calls = e.c.projects["game"], e.c.studio_calls
    t = drive(e, lambda t: bool(sc(e).get("run")))
    run = dict(sc(e)["run"])
    held = sorted(e.c.store.holds("game", "T1"))
    assert calls._free_idle_slot(P, t, run) is False             # no slot: the workstation's own Studio
    assert sorted(e.c.store.holds("game", "T1")) == held
    from foundry_coordinator import slots as SL

    def boom(*a, **k):
        raise RuntimeError("the store is busy")
    # (its own patches only: monkeypatch.undo() would also take away the suite's guards)
    with monkeypatch.context() as m:
        m.setattr(calls, "_slot", lambda P_: {**SL.DEFAULTS, "id": "slot-1"})
        m.setattr(e.c.store, "holds", boom)
        assert calls._free_idle_slot(P, t, run) is False         # said in the log, never raised
    # and the run itself ends as it always did
    t = drive(e, lambda t: any("GATE T1 PASS" in x for _, x in e.client.log))
    assert sc(e)["last"]["result"] == "PASS"


def test_the_end_of_a_real_run_gives_the_slot_back_and_tells_the_session(env, monkeypatch):
    """Through the run's own end: the helper is called there, before the session is prompted,
    and the prompt says that the slot may have moved. (The run itself is the workstation's
    fake pipeline; the slot is put in for the helper alone.)"""
    from foundry_coordinator import slots as SL
    from foundry_coordinator import studio_calls as M
    slot = {**SL.DEFAULTS, "id": "slot-1", "container": "studio-slot-1"}
    lock = SL.lock_name(slot)
    e = env([{"result": "FAIL", "sleep": 0.3}, {"result": "PASS"}])
    P, calls = e.c.projects["game"], e.c.studio_calls
    t = drive(e, lambda t: bool(sc(e).get("run")))
    assert not e.c._acquire(P, t, [lock])
    real, seen = calls._free_idle_slot, []

    def on_a_slot(P_, t_, run_, outcome_=None):
        # (its own patch only: monkeypatch.undo() would also take away the suite's guards)
        with monkeypatch.context() as m:
            m.setattr(calls, "_slot", lambda P__: slot)
            seen.append((len(e.client.log), real(P_, t_, run_, outcome_)))
        return seen[-1][1]
    monkeypatch.setattr(calls, "_free_idle_slot", on_a_slot)
    n = len(e.client.log)
    drive(e, lambda t: len(e.client.log) > n)
    assert seen and seen[0] == (n, True)                         # given back before the prompt went out
    assert lock not in e.c.store.holds("game", "T1") and len(events(e, "slot_released_after_run")) == 1
    text = e.client.log[-1][1]
    assert "GATE T1 FAIL" in text and "The Studio slot this run used is free for other lanes now" in text
    assert "ask for the gate again" in text and M.SLOT_FREED.strip() in text


def test_a_second_run_of_red_rows_and_a_run_at_another_head_keep_the_frames_rule(env, monkeypatch):
    from foundry_coordinator import slots as SL
    slot = {**SL.DEFAULTS, "id": "slot-1", "container": "studio-slot-1"}
    lock = SL.lock_name(slot)
    e = env([{"result": "PASS", "sleep": 0.3}])
    P, calls = e.c.projects["game"], e.c.studio_calls
    t = drive(e, lambda t: bool(sc(e).get("run")))
    run = dict(sc(e)["run"])
    monkeypatch.setattr(calls, "_slot", lambda P_: slot)
    e.c._acquire(P, t, [lock])
    asked = []
    monkeypatch.setattr(calls, "_run_captures", lambda P_, tid, r: asked.append(r["head"]) or [])
    assert calls._free_idle_slot(P, t, {**run, "again": True}) is False        # a second run of red rows
    assert lock in e.c.store.holds("game", "T1") and asked == []
    assert calls._free_idle_slot(P, t, run, {"calls_head": "f" * 40}) is True  # the verdict's own head is read
    assert asked == ["f" * 40]


# ------------------------------------------------------------------ v0.181.389

def test_a_run_that_ends_while_the_project_is_paused_is_read_and_its_result_waits(env, monkeypatch):
    """A paused project starts nothing and prompts no one, and a run that was under way is
    still read: its lines are committed, its slot is given back, and the session gets the
    result when the project goes on."""
    from foundry_coordinator import slots as SL
    from foundry_coordinator import studio_calls as M
    slot = {**SL.DEFAULTS, "id": "slot-1", "container": "studio-slot-1"}
    lock = SL.lock_name(slot)
    e = env([{"result": "FAIL", "sleep": 0.3}, {"result": "PASS"}])
    P, calls = e.c.projects["game"], e.c.studio_calls
    t = drive(e, lambda t: bool(sc(e).get("run")))               # the run is under way
    assert not e.c._acquire(P, t, [lock])
    real = calls._free_idle_slot

    def on_a_slot(P_, t_, run_, outcome_=None):
        with monkeypatch.context() as m:           # (its own patch only)
            m.setattr(calls, "_slot", lambda P__: slot)
            return real(P_, t_, run_, outcome_)
    monkeypatch.setattr(calls, "_free_idle_slot", on_a_slot)
    e.c.store.set_project_paused("game", True, "operator")
    n = len(e.client.log)
    drive(e, lambda t: not sc(e).get("run"))
    assert events(e, "studio_calls_done") and len(e.client.log) == n     # read, and no prompt
    assert lock not in e.c.store.holds("game", "T1")                    # its slot is free
    assert len(events(e, "slot_released_after_run")) == 1
    waits = task(e)["data"][M.UNDELIVERED]
    assert "GATE T1 FAIL" in waits["text"] and len(events(e, "studio_calls_result_waits")) == 1
    assert calls.active(P, "T1")
    for _ in range(5):
        e.c.tick()
        e.now[0] += 5.0
    assert len(e.client.log) == n and task(e)["state"] == "IMPLEMENTING"  # nothing moved
    assert not sc(e).get("run") and not sc(e).get("pending")             # and nothing was started
    e.c.store.set_project_paused("game", False, "operator")
    drive(e, lambda t: len(e.client.log) > n)
    assert len(e.client.log) == n + 1 and "GATE T1 FAIL" in e.client.log[-1][1]
    assert M.UNDELIVERED not in task(e)["data"]
    assert M.SLOT_FREED.strip() in e.client.log[-1][1]


def test_a_result_that_waited_is_not_sent_to_another_session(env):
    from foundry_coordinator import studio_calls as M
    e = env([{"result": "PASS"}])
    P, calls = e.c.projects["game"], e.c.studio_calls
    t = drive(e, lambda t: bool(t.get("session_id")))
    e.c.store.merge_data("game", "T1", **{M.UNDELIVERED: {
        "key": "studio-calls:old", "text": "GATE T1 FAIL (an older session's)", "session": "gone"}})
    n = len(e.client.log)
    assert calls.active(P, "T1")
    calls.tick(P, task(e))
    assert M.UNDELIVERED not in task(e)["data"]
    assert not any("an older session's" in x[1] for x in e.client.log[n:])


def test_a_result_that_waited_goes_with_a_cancelled_sprint(env):
    """It must not keep the sprint "active" for the checks that ask (landing, slot release)."""
    from foundry_coordinator import studio_calls as M
    e = env([{"result": "PASS"}])
    P, calls = e.c.projects["game"], e.c.studio_calls
    drive(e, lambda t: bool(t.get("session_id")))
    e.c.store.merge_data("game", "T1", **{M.UNDELIVERED: {
        "key": "studio-calls:x", "text": "GATE T1 FAIL", "session": task(e)["session_id"]}})
    assert calls.active(P, "T1")
    calls.abort(P, "T1", "cancelled")
    assert M.UNDELIVERED not in task(e)["data"] and not calls.active(P, "T1")
    # and one that is left in the data of a sprint that is no longer being built holds nothing
    e.c.store.merge_data("game", "T1", **{M.UNDELIVERED: {
        "key": "studio-calls:x", "text": "GATE T1 FAIL", "session": "s"}})
    e.c.store.update_task("game", "T1", state="BLOCKED")
    assert not calls.active(P, "T1")


def test_a_result_is_kept_only_for_a_sprint_that_is_being_built(env):
    """A run during verification: its prompt is not sent while paused, as before, and not kept."""
    from foundry_coordinator import studio_calls as M
    e = env([{"result": "PASS"}])
    P, calls = e.c.projects["game"], e.c.studio_calls
    t = drive(e, lambda t: bool(t.get("session_id")))
    e.c.store.set_project_paused("game", True, "operator")
    e.c.store.update_task("game", "T1", state="VERIFYING")
    assert calls._prompt(P, task(e), "text", "studio-calls:k") is False
    assert M.UNDELIVERED not in task(e)["data"]
    e.c.store.update_task("game", "T1", state="IMPLEMENTING")
    assert calls._prompt(P, task(e), "text", "studio-calls:k") is True
    assert task(e)["data"][M.UNDELIVERED]["text"] == "text"


def test_a_result_that_could_not_be_sent_after_the_pause_is_kept_for_the_next_try(env, monkeypatch):
    from foundry_coordinator import studio_calls as M
    e = env([{"result": "PASS"}])
    P, calls = e.c.projects["game"], e.c.studio_calls
    drive(e, lambda t: bool(t.get("session_id")))
    sid = task(e)["session_id"]
    e.c.store.merge_data("game", "T1", **{M.UNDELIVERED: {
        "key": "studio-calls:w", "text": "GATE T1 FAIL (waited)", "session": sid, "since": e.now[0]}})
    sent = []
    monkeypatch.setattr(e.c, "_prompt_primary", lambda P_, t_, text, key: (_ for _ in ()).throw(
        RuntimeError("the agent server is away")))
    calls.tick(P, task(e))
    assert task(e)["data"][M.UNDELIVERED]["text"] == "GATE T1 FAIL (waited)"   # still there
    monkeypatch.setattr(e.c, "_prompt_primary", lambda P_, t_, text, key: sent.append(text) or True)
    calls.tick(P, task(e))
    assert sent == ["GATE T1 FAIL (waited)"] and M.UNDELIVERED not in task(e)["data"]


def test_a_send_that_was_journaled_counts_as_made(env, monkeypatch):
    """The coordinator stopped during the send, or its store was busy right after it: the
    engine never sends a journaled prompt twice, so the waiting text goes and the session's
    turn is read as usual (it would otherwise hold the sprint for a week)."""
    from foundry_coordinator import studio_calls as M
    e = env([{"result": "PASS"}])
    P, calls = e.c.projects["game"], e.c.studio_calls
    drive(e, lambda t: bool(t.get("session_id")))
    sid = task(e)["session_id"]
    e.c.store.merge_data("game", "T1", **{M.UNDELIVERED: {
        "key": "studio-calls:j", "text": "GATE T1 FAIL (waited)", "session": sid, "since": e.now[0]}})
    assert e.c.store.op_begin(f"deliver:game:T1:{sid}:studio-calls:j", "game", "T1",
                              "helper_delivery") is None          # journaled, its end unknown
    n = len(e.client.log)
    calls.tick(P, task(e))
    assert M.UNDELIVERED not in task(e)["data"] and not calls.active(P, "T1")
    assert len(e.client.log) == n                                # and not sent a second time


def test_a_result_that_cannot_be_sent_is_said_once_and_dropped_after_a_week(env, monkeypatch):
    from foundry_coordinator import studio_calls as M
    e = env([{"result": "PASS"}])
    P, calls = e.c.projects["game"], e.c.studio_calls
    drive(e, lambda t: bool(t.get("session_id")))
    sid = task(e)["session_id"]
    e.c.store.merge_data("game", "T1", **{M.UNDELIVERED: {
        "key": "studio-calls:w", "text": "GATE T1 FAIL (waited)", "session": sid, "since": e.now[0]}})
    monkeypatch.setattr(e.c, "_prompt_primary", lambda P_, t_, text, key: (_ for _ in ()).throw(
        RuntimeError("the agent server is away")))

    def warnings():
        return [x for x in events(e, "warning") if "waited out a pause" in str(x.get("detail"))]
    for _ in range(4):
        calls.tick(P, task(e))
    assert len(warnings()) == 1 and task(e)["data"][M.UNDELIVERED]["warned"] is True
    e.now[0] += M.UNDELIVERED_MAX_S + 60
    calls.tick(P, task(e))
    assert M.UNDELIVERED not in task(e)["data"] and len(warnings()) == 2
    assert "for a week and was dropped" in str(warnings()[-1].get("detail"))


def test_a_slot_that_was_given_back_is_not_called_busy_while_its_result_waits(env):
    """`active` keeps the sprint's step for the result; whoever asks about Studio or the slot
    asks `running`."""
    from foundry_coordinator import studio_calls as M
    e = env([{"result": "PASS"}])
    P, calls = e.c.projects["game"], e.c.studio_calls
    drive(e, lambda t: bool(t.get("session_id")))
    e.c.store.merge_data("game", "T1", **{M.UNDELIVERED: {
        "key": "studio-calls:w", "text": "x", "session": task(e)["session_id"], "since": e.now[0]}})
    assert calls.active(P, "T1") and not calls.running(P, "T1")
    assert e.c._idle_slot_lock(P, "T1", "slot:slot-1") is True
