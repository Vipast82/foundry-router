"""v0.181.376, the coordinator's smaller faults: a busy database never ends the process, records
keep what was merged beside them and still parse when shortened, and what a tool, a tunnel, a
check or a judge left half done is finished, told or tried again."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest

from foundry_coordinator import (artifacts, asset_judge, assistant, bg_checks, check_progress, cli,
                                 frontier, lane_tunnel, repair, review, second_look, selfheal,
                                 telemetry)
from foundry_coordinator import scope as SC
from foundry_coordinator import states as S
from foundry_coordinator.adapters.git import Workspace
from foundry_coordinator.evidence import EvidenceLedger
from foundry_coordinator.recovery import review_route
from foundry_coordinator.store import Store, fit_json
from tests.coordinator.fixtures_evidence import (add_sessions, make_P, msg, suite_output, tool)
from tests.coordinator.helpers import (FakeFoundry, coordinator, git, make_repo,
                                       write_ok, write_profile)
from tests.coordinator.test_lane_advisory import mk  # noqa: F401  (fixture)
from tests.coordinator.test_lane_tunnel import SLOT, Fake, Proc
from tests.coordinator.test_lead_manager import env as lead_env  # noqa: F401  (fixture)
from tests.coordinator.test_lead_manager import open_case, task
from tests.coordinator.test_repair_workspace import FakeFoundry as ReviewFoundry
from tests.coordinator.test_repair_workspace import P as ReviewP
from tests.coordinator.test_repair_workspace import _committed, router, ws  # noqa: F401  (fixtures)
from tests.coordinator.test_selfheal import game

T1 = {"id": "T1", "title": "one", "spec": "Write src/a.txt.", "scope": ["src/a.txt"]}


def small(tmp_path, script=None, **kw):
    root, _ = make_repo(tmp_path, "game", [T1])
    prof = write_profile(tmp_path, "game", root, publish="none", **kw)
    c = coordinator(tmp_path, [prof], {"game": script or write_ok("src/a.txt")})
    c.approve("game", "T1", [], "victor")
    return c, c.projects["game"], root


# ---- the engine -------------------------------------------------------------------------------

def test_a_locked_database_costs_one_tick_and_a_broken_one_ends_the_process(tmp_path):
    c, _, _ = small(tmp_path)
    real, n = c.tick, []

    def tick():
        n.append(1)
        if len(n) == 1:
            raise sqlite3.OperationalError("database is locked")
        return real()
    c.tick = tick
    c.run(poll_seconds=0, max_ticks=3)
    assert len(n) == 3

    def broken():
        n.append(1)
        raise sqlite3.OperationalError("disk I/O error")
    c.tick = broken
    n.clear()
    with pytest.raises(sqlite3.OperationalError):
        c.run(poll_seconds=0)
    assert len(n) == 5


def test_a_rule_taken_out_while_the_sprint_waits_lets_it_go_on(tmp_path):
    c, P, _ = small(tmp_path)
    head = P.ws.head()
    c.store.update_task("game", "T1", state=S.AWAITING_HUMAN, head_sha=head, closeout_id="c1")
    c.store.merge_data("game", "T1", stage="after_close", awaiting_kinds=["visual"])
    c._awaiting(P, c.store.task("game", "T1"))
    assert c.store.task("game", "T1")["state"] == S.COMPLETE


def test_a_transition_keeps_what_another_writer_merged_meanwhile(tmp_path):
    c, _, _ = small(tmp_path)
    st = c.store
    st.merge_data("game", "T1", old="x", gone="y")
    st.update_task("game", "T1", state=S.IMPLEMENTING)
    t = st.task("game", "T1")
    st.merge_data("game", "T1", scope_grants=[{"path": "a"}], old="newer")
    data = {k: v for k, v in t["data"].items() if k != "gone"}
    st.transition("game", "T1", S.PAUSED, {"reason": "r", "resume_state": S.IMPLEMENTING},
                  data_was=t["data"], data={**data, "added": 1})
    got = st.task("game", "T1")["data"]
    assert got["scope_grants"] == [{"path": "a"}] and got["old"] == "newer"
    assert got["added"] == 1 and "gone" not in got


def test_an_operators_pause_keeps_a_grant_written_beside_it(tmp_path):
    c, P, _ = small(tmp_path)
    real = c.store.transition

    def transition(*a, **kw):
        c.store.merge_data("game", "T1", scope_grants=[{"path": "x"}])     # another process
        return real(*a, **kw)
    c.store.transition = transition
    c.pause("game", "T1", "wait", actor="victor")
    t = c.store.task("game", "T1")
    assert t["state"] == S.PAUSED and t["data"]["scope_grants"] == [{"path": "x"}]


def test_a_key_put_into_an_empty_task_data_is_written(tmp_path):
    c, P, _ = small(tmp_path)
    c.store.x("UPDATE tasks SET data='{}' WHERE task_id='T1'")
    data = c.store.task("game", "T1")["data"]
    data["new"] = 1                                                   # changed in place
    c.store.transition("game", "T1", S.PAUSED, {"reason": "x", "resume_state": "READY"},
                       data_was=data, data=data)
    assert c.store.task("game", "T1")["data"].get("new") == 1


def test_a_long_event_detail_still_parses_and_keeps_its_short_keys(tmp_path):
    st = Store(str(tmp_path / "s.sqlite"))
    st.event("p", "T1", "x", detail={"text": "a" * 10_000, "why": "short", "rows": ["b" * 50] * 300})
    raw = st.q("SELECT detail FROM events")[0]["detail"]
    d = json.loads(raw)
    assert len(raw) <= 4000 and d["why"] == "short" and d["text"].startswith("aaa")
    assert fit_json('{"a": 1}', 100) == '{"a": 1}'
    # an id, a hash and a path stay whole, or go with their list
    pics = [{"path": f"docs/evidence/T1/pic-{i:02}-" + "x" * 40 + ".png", "sha256": f"{i:064x}",
             "finding": "y" * 400} for i in range(40)]
    d = json.loads(fit_json(json.dumps({"revision": "a" * 40, "pictures": pics}), 4000))
    assert d["revision"] == "a" * 40 and d["pictures"]
    assert all(p["sha256"] == f"{i:064x}" for i, p in enumerate(d["pictures"]))
    many = json.dumps({f"k{i}": i for i in range(3000)})
    assert len(fit_json(many, 1000)) <= 1000 and json.loads(fit_json(many, 1000))


def test_the_newest_decisions_stay_when_the_block_is_full(tmp_path):
    c, P, _ = small(tmp_path, extra="\n[lifecycle]\nenabled = true\n")
    rows = [{"status": "answered", "kind": "k", "question": f"question {i} " + "q" * 200,
             "answer": f"answer {i}", "authority": "operator", "decision_id": f"d{i}"}
            for i in range(30)]
    from foundry_coordinator.obligations import Obligations
    ob = Obligations(c.store)
    ob.active_decisions = lambda *a: rows
    text = ob.decisions_block("game", "T1")
    assert len(text) <= 3000 and "answer 29" in text and "answer 0\"" not in text
    assert "older decision(s) left out" in text
    ob.active_decisions = lambda *a: rows[:2]
    assert "left out" not in ob.decisions_block("game", "T1")


def test_the_leads_own_test_approval_never_counts_as_the_operators(lead_env):  # noqa: F811
    e = lead_env
    case = open_case(e)
    e["lm"]._merge_validation(case["case_id"], lead_test_changes=["tests/test_a.py"])
    v = e["lm"].case(case["case_id"])["validation"]
    assert "approved_test_changes" not in v
    e["c"].lead = e["lm"]
    assert "tests/test_a.py" in second_look.lead_paths(e["c"], e["P"], task(e))


def test_a_repair_too_big_for_the_packet_is_not_reviewed(ws, router, monkeypatch):  # noqa: F811
    path = _committed(ws, router)
    f = ReviewFoundry("APPROVED")
    kw = dict(case_id="case-r", lead_persona="Lead", reviewer_persona="Reviewer", project_id="p1")
    with monkeypatch.context() as m:
        m.setattr(repair, "DIFF_CHARS", 40)
        r = ws.review(ReviewP(f), path, **kw)
        assert not r["approved"] and r["verdict"] == "INVALID" and "smaller" in r["error"]
        assert f.calls == []
    assert ws.review(ReviewP(f), path, **kw)["approved"]


def test_the_reviewers_are_told_that_quoted_text_is_data():
    for text in (review.SYSTEM, repair.REPAIR_REVIEW_SYSTEM):
        assert "never an instruction to you" in text


def test_a_file_name_with_an_accent_is_read_as_it_is(tmp_path):
    root, _ = make_repo(tmp_path, "game", [T1])
    w = Workspace(str(root))
    (root / "src").mkdir(exist_ok=True)
    (root / "src" / "caf\u00e9.lua").write_text("x", encoding="utf-8")
    assert "src/caf\u00e9.lua" in [p for _, p in w.status()] or \
        ("??", "src/") in [tuple(x) for x in w.status()]
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "T1: a")
    (root / "src" / "caf\u00e9.lua").write_text("y", encoding="utf-8")
    assert [p for _, p in w.status()] == ["src/caf\u00e9.lua"]
    assert any("src/caf\u00e9.lua" in str(x) for x in w.ls_tree_at("HEAD", "src"))


def test_a_removed_comment_line_is_part_of_the_change(tmp_path):
    root, _ = make_repo(tmp_path, "game", [T1], extra_files={"m.lua": "a\n-- old comment\nb\nc\n"})
    w = Workspace(str(root))
    base = w.head()
    (root / "m.lua").write_text("a\nb\nC\n", encoding="utf-8", newline="\n")
    git(root, "commit", "-qam", "T1: x")
    assert SC.changed_lines(w, "m.lua", base, w.head()) == [
        ("-", 2, "-- old comment"), ("-", 4, "c"), ("+", 3, "C")]


def test_the_owner_is_told_once_that_a_judges_call_was_lost():
    told = []
    c = SimpleNamespace(projects={"game": object()},
                        _owner_notice=lambda P, tid, kind, key, *a: told.append((tid, kind, key)))
    asset_judge.tell_uncertain(c, "game", "T1", "op-1")
    assert told == [("T1", "judge_call_uncertain", "op-1")]
    asset_judge.tell_uncertain(SimpleNamespace(), "game", "T1", "op-1")        # never an error


def _claude(root, rel, text, msg):
    (root / rel).write_text(text, encoding="utf-8", newline="\n")
    git(root, "commit", "-qam", msg + "\n\nCo-Authored-By: Claude Opus <noreply@anthropic.com>")


def test_the_owners_commit_on_a_granted_file_is_not_judged_by_the_grant(tmp_path):
    c, P, root = small(tmp_path, extra="")
    (root / "run.lua").write_text("ROWS = 1\nTIMEOUT = 30\n", encoding="utf-8", newline="\n")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "base")
    base = P.ws.head()
    c.store.merge_data("game", "T1", scope_grants=[
        {"path": "run.lua", "rule": "rows", "constraints": {"lines": [r"^ROWS = \d+$"]}}])
    _claude(root, "run.lua", "ROWS = 1\nTIMEOUT = 60\n", "docs: a longer timeout")
    (root / "run.lua").write_text("ROWS = 2\nTIMEOUT = 60\n", encoding="utf-8", newline="\n")
    git(root, "commit", "-qam", "T1: rows")
    t = c.store.task("game", "T1")
    spec = P.adapter.describe("T1")
    [r] = SC.grant_checks(P, t, spec, base, P.ws.head(), c.store)
    assert r.result == "PASS", r.detail
    # made while the sprint's own session had the checkout, the trailer proves nothing
    c.store.add_session("s1", "game", "T1", "r1", "implementer", "implement", 1, "kilo", "p")
    c.store.x("UPDATE sessions SET created_ts=?, prompt_ts=? WHERE session_id='s1'",
              (time.time() - 3600, time.time() - 3600))
    [r] = SC.grant_checks(P, t, spec, base, P.ws.head(), c.store)
    assert r.result == "FAIL" and "TIMEOUT" in r.detail


def test_the_launch_assistant_binds_with_a_role_the_router_takes(tmp_path):
    c, P, _ = small(tmp_path)
    ff = P.foundry
    assert isinstance(ff, FakeFoundry)
    ff.chat = lambda *a, **k: ('{"summary": "s", "steps": [], "questions": []}', {})
    assistant.Assistant(c, persona_fn=lambda P: "Planner").plan(P, "go on", "victor")
    assert [b["role"] for b in ff.binds if b["session_id"].startswith("assistant-")] == \
        ["coordinator"]


# ---- the parts beside it ----------------------------------------------------------------------

def test_half_an_emoji_does_not_hide_the_evidence_after_it(tmp_path):
    st = Store(str(tmp_path / "s.sqlite"))
    led = EvidenceLedger(st, str(tmp_path / "state"))
    add_sessions(st, "p", "T1", ["s1"])
    P = make_P("p", None, {"s1": [msg("m1", [
        tool("p1", "run_tests CORE", "\ud83d\n" + suite_output("CORE", 3), call="c1", start=1),
        tool("p2", "run_tests UI_01", suite_output("UI_01", 4), call="c2", start=2)])]})
    rep = led.recover(P, {"task_id": "T1", "run_id": "run1"})
    assert not rep["errors"] and {r["part_id"] for r in led.records("p", "T1")} == {"p1", "p2"}


def test_a_part_that_never_reads_is_stepped_over_the_third_time(tmp_path):
    st = Store(str(tmp_path / "s.sqlite"))
    led = EvidenceLedger(st, str(tmp_path / "state"))
    add_sessions(st, "p", "T1", ["s1"])
    P = make_P("p", None, {"s1": [msg("m1", [
        tool("p1", "run_tests CORE", suite_output("CORE", 3), call="c1", start=1),
        tool("p2", "run_tests UI_01", suite_output("UI_01", 4), call="c2", start=2)])]})
    real = led._part

    def part(P_, t, tv, p, *a, **k):
        if p.get("id") == "p1":
            raise ValueError("odd content")
        return real(P_, t, tv, p, *a, **k)
    led._part = part
    for want in (set(), set(), {"p2"}):
        led.recover(P, {"task_id": "T1", "run_id": "run1"})
        assert {r["part_id"] for r in led.records("p", "T1")} == want
    assert [e["kind"] for e in st.q("SELECT kind FROM events")].count("evidence_part_skipped") == 1


def test_a_stop_the_agent_server_did_not_confirm_is_tried_again(tmp_path):
    c, P, clk, client, _, _ = game(tmp_path)
    old = client.start_session(directory=P.profile.workspace, title="x", persona="p",
                               agent="code", metadata={}, permissions=[])
    client.sessions[old]["pending"] = False
    c.store.add_session(old, "game", "T1", "r0", "implementer", "implement", 1, "kilo", "p")
    c.store.update_session(old, status="prompted", prompt_ts=clk())
    c.store.update_task("game", "T1", state=S.READY, session_id=None)
    client.abort = lambda *a, **k: False
    clk.advance(1900)
    [act] = [a for a in selfheal.dead_sessions(c, P) if a["rule"] == "orphan_session"]
    assert act["evidence"]["aborted"] is False and c.store.meta(f"abort_pending:{old}")


def test_a_closed_repair_names_its_result(tmp_path):
    c, P, _ = small(tmp_path)
    from foundry_coordinator.recovery import Recovery
    rc = Recovery(c.store)
    for run in ("r1", "r2"):
        rc.store.x("INSERT INTO repairs (repair_id, project_id, task_id, attempt, run_id, "
                   "assignment, ts) VALUES (?,?,?,?,?,?,?)", (f"rep-{run}", "game", "T1", 2, run,
                                                             "{}", 1.0))
    rc.close_repair(P, {"task_id": "T1", "run_id": "r2"}, end_rev="abc", diff_files=["a"],
                    outcome="committed")
    got = {r["run_id"]: r["outcome"] for r in c.store.q("SELECT run_id, outcome FROM repairs")}
    assert got == {"r1": None, "r2": "committed"}


def test_each_project_has_its_own_timer_for_child_sessions(tmp_path):
    b, asked = _bridge(tmp_path, lambda batch: {}), []
    o = SimpleNamespace(statuses=lambda d: {}, caps={}, transcript=lambda *a, **k: [],
                        children=lambda sid, d: asked.append(sid) or [])
    b.projects = {p: SimpleNamespace(id=p, profile=SimpleNamespace(workspace=f"/{p}"))
                  for p in ("a", "b")}
    b.obs = {"a": o, "b": o}
    b._slow = lambda *a: None
    b.watch = {f"s-{p}": {"project_id": p, "task_id": "T1"} for p in ("a", "b")}
    for p, P in b.projects.items():
        try:
            b._kilo_facts(p, P, [], [], 1000.0)
        except AttributeError:
            pass                                     # (the transcripts, not asked here)
    assert asked == ["s-a", "s-b"]


def _arts(tmp_path):
    w = tmp_path / "ws"
    (w / "docs/evidence/T1").mkdir(parents=True)
    clock = [1000.0]
    a = artifacts.ArtifactStore(Store(str(tmp_path / "s.sqlite")), str(tmp_path / "state"),
                                clock=lambda: clock[0])
    return w, a, clock


def test_a_picture_whose_copy_expired_is_stored_again(tmp_path):
    from tests.coordinator.test_lane_infra import _rec, png
    w, a, clock = _arts(tmp_path)
    (w / "docs/evidence/T2").mkdir()
    (w / "docs/evidence/T2/m.png").write_bytes(png())
    first = _rec(a, w, "docs/evidence/T2/m.png")["artifact"]
    clock[0] += 31 * 86400
    assert a.prune(30) == 1 and not os.path.exists(first["store_path"])
    again = _rec(a, w, "docs/evidence/T2/m.png")["artifact"]
    assert again["status"] == "current" and os.path.exists(again["store_path"])


def test_snapshots_of_a_finished_sprint_go_with_their_file_copies(tmp_path):
    w, a, clock = _arts(tmp_path)
    st = a.store
    fake = SimpleNamespace(head=lambda: "h" * 40, status=lambda: [])

    def snap(tid, text):
        (w / "main.luau").write_text(text, encoding="utf-8")
        return a.source_snapshot(ws=fake, project_id="p", task_id=tid, run_id="r", workspace=str(w),
                                 patterns=["main.luau"])["manifest"]["main.luau"][:32]
    for tid, state in (("T1", S.COMPLETE), ("T2", S.IMPLEMENTING)):
        st.x("INSERT INTO tasks (project_id, task_id, state, data) VALUES ('p',?,?,'{}')",
             (tid, state))
    done, live = snap("T1", "one"), snap("T2", "two")
    blobs = os.path.join(a.state_dir, "snapshots", "p", "blobs")
    clock[0] += 31 * 86400
    a.prune(30)
    assert os.listdir(blobs) == [live] and done != live
    assert [r["task_id"] for r in st.q("SELECT task_id FROM source_snapshots")] == ["T2"]


def test_every_command_says_whether_it_writes(monkeypatch):
    """A new command belongs in cli._WRITING, or here."""
    reading = {("doctor", None), ("status", None), ("run", None), ("bridge", None),
               ("history", None), ("reviews", None), ("events", None), ("log", None),
               ("new-game", None), ("queue", "show"), ("tracks", "analyze"), ("tracks", "status"),
               ("tracks", "plans"),
               ("memory", "status"), ("memory", "search"), ("memory", "slice"), ("memory", "check"), ("find", None),
               ("playbook", "status"), ("playbook", "search"), ("orders", "list"),
               ("prep", "list"), ("prep", "status"), ("kit", "status"), ("frontier", "status"),
               ("slot-keep", "status"), ("new-project", None), ("kilo-delete-try", None),
               # (--apply writes the game's own file, and the installers run it from the deploy
               # folder while an older coordinator may still be up)
               ("kilo-config", None), ("agent-config", None),
               ("studio-calls", "list"), ("studio-calls", "show"), ("studio-calls", "status")}
    got = []

    def grab(ap):
        got.append(ap)
        raise KeyboardInterrupt
    real = cli._add_force
    monkeypatch.setattr(cli, "_add_force", grab)
    with pytest.raises(KeyboardInterrupt):
        cli.main(["status"])

    def subs(p):
        return next((a.choices for a in p._actions
                     if isinstance(a, argparse._SubParsersAction)), None)
    leaves = set()
    for cmd, p in subs(got[0]).items():
        words = subs(p) or next((a.choices for a in p._actions if a.choices
                                 and a.dest in ("action", "kcmd")), None) or [None]
        leaves |= {(cmd, w) for w in words}
    unmarked = {x for x in leaves if x not in cli._WRITING and (x[0], None) not in cli._WRITING
                and x not in reading}
    assert not unmarked
    assert {x for x in cli._WRITING if x[1] is not None} <= leaves
    ap = got[0]
    real(ap)
    a = ap.parse_args(["tracks", "set-slot", "game", "ui", "slot-1", "--force"])
    assert cli._writes(a) and a.force_version
    assert cli._writes(ap.parse_args(["slot-keep", "game", "push"]))
    assert not cli._writes(ap.parse_args(["slot-keep", "game", "status"]))
    assert not cli._writes(ap.parse_args(["kilo-config", "game", "--apply"]))
    assert cli._writes(ap.parse_args(["tick"]))


def test_an_older_heads_checks_never_show_as_the_new_heads():
    jobs, go = bg_checks.BackgroundChecks(time.time), threading.Event()
    seen = []

    def old():
        check_progress.start("p", "T", "old-check")
        go.wait(10)
        check_progress.finish("p", "T", "lint", "FAIL")
        return ["old"]

    def new():
        check_progress.start("p", "T", "lint")
        seen.append(1)
        return ["new"]
    assert jobs.run(("p", "T", "verify", "h1"), old, 0.2, 4)[0] == "running"
    # the forgotten job still works: it holds its place
    assert jobs.run(("p", "T", "verify", "h2"), new, 0.2, 1)[0] == "queued" and not seen
    assert jobs.left()[0]["label"] == "T verify (an older commit)" and not jobs.running()
    assert jobs.run(("p", "T", "verify", "h2"), new, 5, 4) == ("done", ["new"])
    go.set()
    for _ in range(100):
        if not jobs.left():
            break
        time.sleep(0.02)
    row = check_progress._runs[("p", "T")]["checks"]
    assert set(row) == {"lint"} and row["lint"]["state"] == "running"
    jobs.shutdown()


def test_a_check_that_hangs_does_not_hold_a_place_for_ever(monkeypatch):
    jobs, go = bg_checks.BackgroundChecks(time.time), threading.Event()
    assert jobs.run(("p", "T", "verify", "h1"), lambda: go.wait(10), 0.05, 1)[0] == "running"
    jobs.drop(lambda k: False)
    assert jobs.run(("p", "U", "verify", "h1"), list, 5, 1) == ("queued", 1)
    monkeypatch.setattr(bg_checks, "LEFT_MAX_S", 0)
    assert jobs.run(("p", "U", "verify", "h1"), list, 5, 1) == ("done", [])
    go.set()
    jobs.shutdown()


def test_a_tunnel_taken_away_while_ssh_starts_is_closed():
    f = Fake()
    m = lane_tunnel.TunnelManager(popen=None, run=f.run, clock=lambda: f.now,
                                  pick_port=lambda: next(f.ports),
                                  is_open=lambda p: True, sleep=lambda s: None,
                                  probe=lambda *a, **k: 200, log_dir=lambda: f.logs)
    procs = []

    def popen(argv, **kw):
        m.configure({}, start_thread=False)          # the slot is taken off meanwhile
        procs.append(Proc())
        return procs[0]
    m.popen = popen
    m.configure({"s1": dict(SLOT)}, start_thread=False)
    m.poll()
    assert procs[0].rc is not None and m.endpoint("s1") is None and m.view() == {}


def test_a_stopped_manager_leaves_no_ssh_behind():
    f = Fake()
    m = lane_tunnel.TunnelManager(popen=lambda a, **k: f.procs.append(Proc()) or f.procs[-1],
                                  run=f.run, clock=lambda: f.now, pick_port=lambda: next(f.ports),
                                  is_open=lambda p: True, sleep=lambda s: None,
                                  probe=lambda *a, **k: 200, log_dir=lambda: f.logs)
    m.configure({"s1": dict(SLOT), "s2": dict(SLOT)}, start_thread=False)
    m.poll()
    assert len(f.procs) == 2 and m.endpoint("s1") and m.endpoint("s2")
    m.stop()
    assert all(p.rc is not None for p in f.procs) and m.view() == {}


def test_a_model_switch_refused_once_is_tried_again_after_a_release(tmp_path, monkeypatch):
    st, now = Store(str(tmp_path / "s.sqlite")), [1000.0]
    f = SimpleNamespace(store=st, clock=lambda: now[0])
    st.set_meta("frontier_unsupported:game", json.dumps(
        {"why": "served by another", "version": frontier.__version__, "ts": now[0]}))

    def why(pid="game"):
        return frontier.FrontierPhase._refusal(f, None, pid, "T1", None,
                                               {"enabled": True, "persona": "F"})
    assert "served by another" in why()
    assert "served by another" not in why("other")
    with monkeypatch.context() as m:
        m.setattr(frontier, "__version__", "9.9.9")
        assert "served by another" not in why()
    now[0] += 90000
    assert "served by another" not in why()


def _bridge(tmp_path, answer):
    st = Store(str(tmp_path / "b.sqlite"))
    logs = []
    b = telemetry.TelemetryBridge([], st.path, SimpleNamespace(telemetry=answer, key=""),
                                  observers={}, use_events=False, log=logs.append)
    b.logs = logs
    return b


def test_one_observation_the_router_refuses_does_not_hold_the_others(tmp_path):
    got = []

    def answer(batch):
        if any(o["n"] == 3 for o in batch["observations"]):
            raise RuntimeError("telemetry: HTTP 500 internal error")
        got.extend(o["n"] for o in batch["observations"])
        return {}
    b, done = _bridge(tmp_path, answer), []
    obs = [{"type": "task", "n": i} for i in range(6)]
    for _ in range(3):
        assert not b._send(obs, [lambda: done.append(1)])
    assert b._send(obs, [lambda: done.append(1)]) and done == [1]
    assert sorted(got) == [0, 1, 2, 4, 5] and any("left out" in x for x in b.logs)


def test_a_router_that_refuses_everything_loses_nothing(tmp_path):
    def answer(batch):
        raise RuntimeError("telemetry: HTTP 500 internal error")
    b, done = _bridge(tmp_path, answer), []
    for _ in range(6):
        assert not b._send([{"type": "task", "n": 1}], [lambda: done.append(1)])
    assert not done and not any("left out" in x for x in b.logs)


def test_a_finding_about_the_products_permissions_goes_to_the_session():
    def route(**f):
        return review_route({"verdict": "CHANGES_REQUIRED", "findings": [
            {"severity": "major", **f}]})
    assert route(text="players without the pass get 403 from the shop") == "product_changes"
    assert route(text="permission denied for guests", file="src/shop.lua") == "product_changes"
    assert route(text="I could not open the review packet: access denied") == "access_blocked"
    # the form asks for a file name, so the usual one names a source file, or the packet itself
    for f in ({"file": "src/shop.lua", "message": "could not open this file in the review packet: access denied"},
              {"file": "review packet", "message": "access denied when opening it"},
              {"file": "", "message": "could not access the diff: 403"}):
        assert route(**f) == "access_blocked", f
    for m in ("players who buy the starter bundle get a 403 from the shop",
              "the client's trade packet is answered with permission denied",
              "a script attached to the door returns access denied",
              "Packet handler for trades returns 403 to guests",
              "the item id in the packet is wrong, so the buyer gets permission denied"):
        assert route(file="src/server/Shop.lua", message=m) == "product_changes", m
    for m in ("could not open the packet: access denied", "The packet could not be opened (403)",
              "cannot access the attached files: permission denied",
              "cannot open src/a.lua in the packet: access denied"):
        assert route(file="src/server/Shop.lua", message=m) == "access_blocked", m
    assert route(file="packet.lua", message="guests get 403") == "product_changes"
    assert route(file="src/shop.lua", message="the cost included in the receipt gives a 403") == "product_changes"


def test_a_changed_key_is_hidden_as_well(lead_env, monkeypatch):  # noqa: F811
    lm, P = lead_env["lm"], lead_env["P"]
    known = [set()]
    monkeypatch.setattr(lm, "_known_secrets", lambda P: known[0])
    word = "plainword-one-1234"
    assert word in lm._red(P.id, f"x {word} y")
    known[0] = {word}
    assert word not in lm._red(P.id, f"x {word} y")
    known[0] = {"plainword-two-5678"}
    out = lm._red(P.id, f"{word} plainword-two-5678")
    assert word not in out and "plainword-two-5678" not in out


def test_the_lead_view_tells_the_rights_the_session_has(lead_env, monkeypatch):  # noqa: F811
    lm, P = lead_env["lm"], lead_env["P"]
    assert "edit" in lm.view(P, "T1")["tools"]["denied"]
    s = {**lm.settings(P), "write_access": True}
    monkeypatch.setattr(lm, "settings", lambda P: s)
    tools = lm.view(P, "T1")["tools"]
    assert "edit" not in tools["denied"] and "read-only" not in json.dumps(tools)


def test_two_projects_keep_their_own_research_answer(mk):                # noqa: F811
    env = mk("[lanes.research]\nenabled = true\n")
    c = env["c"]
    P = list(c.projects.values())[0]
    lanes = c.helpers.lanes
    u = {"unit_id": "u1", "packet": json.dumps({"symbol": "Part.Foo"}), "envelope": "{}",
         "task_id": "T2"}
    a = {"sources": ["https://create.roblox.com/docs/x"]}
    c.store.x("INSERT INTO helper_units (unit_id, envelope) VALUES ('u1','{}'), ('u2','{}')")
    lanes._after_research(P, u, a)
    lanes._after_research(SimpleNamespace(id="other", profile=P.profile), {**u, "unit_id": "u2"}, a)
    rows = c.store.q("SELECT project_id, unit_id FROM lane_cache ORDER BY project_id")
    assert [(r["project_id"], r["unit_id"]) for r in rows] == [("game", "u1"), ("other", "u2")]
