"""v0.181.370: the code review's findings on the gate fixes, through the functions behind them.

- The track merge gate's runner gets the list of recorded results (its baseline, its carries).
- A runner that ends while the coordinator reads its verdict is taken in, not "no verdict".
- A suite red at the base with no failing assertion named is excused when it is the same now.
- An empty hash map is not "Studio is stale": the files are compared with HEAD instead.
- With Rojo, a script edited in Studio or a working copy whose bytes git does not show is the
  owner's stop (no Rojo restart), and uncommitted changes outside the sprint's files are the
  owner's too; an older commit's copy is still a sync that is behind.
- A carried Lune PASS needs the runner's last line, as a fresh one does.
- The new stop texts have their advice (the session, the owner, or one rerun).
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from types import SimpleNamespace

import pytest

from foundry_coordinator import autoheal as AH
from foundry_coordinator import gate_results as GR
from foundry_coordinator import states as S
from foundry_coordinator import studio_calls as SC
from foundry_coordinator.projects.roblox import lune_cache
from foundry_coordinator.projects.roblox import studio_gate as G
from foundry_coordinator.projects.roblox.adapter import LUNE_PASS_RULE, RobloxGameAdapter
from tests.coordinator.helpers import git
from tests.coordinator.test_fast_lane import GREEN, env, fl  # noqa: F401
from tests.coordinator import test_tracks_merge as TM


# ---------------------------------------------------------------- the merge gate's results list
def test_the_track_merge_gate_runner_gets_the_recorded_results(tmp_path, monkeypatch):
    c, P, clock, root = TM.env(tmp_path)
    c.tracks.create(P, "blender", ["B1"])
    row = c.store.track("game", "blender")
    m = c.tracks.merger
    got = {}
    monkeypatch.setattr(m, "_spec", lambda P, row: SimpleNamespace(task_id="B1"))
    monkeypatch.setattr(m, "_carried", lambda *a: False)
    monkeypatch.setattr(m, "_merged_files", lambda P, row: ["src/a.lua"])
    monkeypatch.setattr(m, "_studio_gate", lambda P, row: True)
    monkeypatch.setattr(m.tm.resources, "admit_studio", lambda *a: (True, ""))
    fast = c.fast_lane
    monkeypatch.setattr(fast, "_command", lambda P, tid, files, run_id: ["runner"])

    def spawn(cmd, log, run_id, results=None):
        got["results"] = results
        return SimpleNamespace(pid=4242)
    monkeypatch.setattr(fast, "_spawn", spawn)
    v = {"schema": 1, "sprint": "B1", "head": "a" * 40, "mode": "baseline", "run_id": "r",
         "result": "PASS", "checks": []}
    GR.record(c.store, "game", "B1", v)
    m._gate(P, row)
    assert got["results"] == GR.allowed(c.store, P, "B1")
    assert got["results"] not in (None, "", "none")


# ---------------------------------------------------------------- a runner that ends as it is read
def test_a_baseline_runner_that_ends_as_its_verdict_is_read_is_taken_in(env, tmp_path):
    e = env([GREEN])
    e.c.approve("game", "T1", [], "victor")
    P = e.c.projects["game"]
    lane = e.c.fast_lane
    t = e.c.store.task("game", "T1")
    head = P.ws.head()
    gd = lane._gate_dir(P, "T1")
    os.makedirs(gd, exist_ok=True)
    v = {"schema": 1, "sprint": "T1", "head": head, "mode": "baseline", "run_id": "r1",
         "result": "PASS", "checks": []}
    with open(os.path.join(gd, f"{head[:12]}.baseline.json"), "w", encoding="utf-8") as f:
        json.dump(v, f)
    log = str(tmp_path / "base.log")
    with open(log, "w", encoding="utf-8") as f:
        f.write("$ runner\n")
    data = lane._fl(P, "T1")
    data["baseline"] = {"status": "running", "head": head, "run_id": "r1", "pid": 1, "log": log,
                        "started": 0, "wall": time.time(), "signed": True}
    lane._save(P, "T1", data)

    class Ends:
        pid, returncode = 1, 0

        def poll(self):
            # the runner's last line lands as it ends: after any read of the verdict before this
            with open(log, "a", encoding="utf-8") as f:
                f.write(GR.line("r1", v) + "\n")
            return 0
    lane._procs[(P.id, "T1", f"baseline:{head}")] = Ends()
    assert lane.baseline_hold(P, t) is False
    assert fl(e)["baseline"]["status"] == "done", fl(e)["baseline"]


# ---------------------------------------------------------------- a red suite with no name
def _rc(cid, result, detail="", required=True):
    return {"id": cid, "result": result, "required": required, "detail": detail}


def _suite(fails, passed=40):
    return {**_rc("regression.S12", "FAIL", f"SUITE S12 pass={passed} fail=0 expect=42 VERDICT FAIL"),
            "fails": fails}


def test_a_red_suite_with_no_assertion_named_is_excused_when_it_is_the_same():
    base = {"head": "b" * 40, "checks": [_suite([])]}
    assert G.apply_baseline([_suite([])], base)["pre_existing"] == ["regression.S12"]
    # fewer passing now: worse
    assert G.apply_baseline([_suite([], passed=39)], base)["new_or_worse"] == ["regression.S12"]
    # an assertion named now that the base did not have: new
    assert G.apply_baseline([_suite(["fog missing"])], base)["new_or_worse"] == ["regression.S12"]


# ---------------------------------------------------------------- an empty hash map
def test_an_empty_hash_map_compares_every_script_and_is_not_stale():
    seen = []
    fake = SimpleNamespace(checks=[], live_verify=lambda exp, cid: seen.append("live"),
                           verify_all=lambda cid: seen.append("all") or {"result": "PASS"})
    G.Gate.studio_is_head(fake, {}, "host.live_hash")
    assert seen == ["all"]                    # no "no hash map" row, so no stale stop

    def row(result):
        fake.checks.append({"result": result, "detail": "x"})
    fake.live_verify = lambda exp, cid: (seen.append("live"), row("PASS"))
    G.Gate.studio_is_head(fake, {"src/a.lua": "00000000"}, "host.live_hash")
    assert seen[-2:] == ["live", "all"]


# ---------------------------------------------------------------- Rojo: what Studio's copy is
@pytest.fixture
def game(tmp_path):
    r = tmp_path / "g"
    (r / "src").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(r)], check=True)
    git(str(r), "config", "user.email", "t@t")
    git(str(r), "config", "user.name", "t")
    git(str(r), "config", "core.autocrlf", "false")
    (r / "src" / "a.lua").write_bytes(b"return 1\n")
    git(str(r), "add", "-A")
    git(str(r), "commit", "-q", "-m", "one")
    (r / "src" / "a.lua").write_bytes(b"return 2\n")
    git(str(r), "commit", "-q", "-am", "two")
    return r


def _g(repo, live, head=None):
    head = head or G.fnv1a32_hex(b"return 2\n")
    return SimpleNamespace(repo=str(repo), run_cmd=G.default_run_cmd, sync="rojo", head="HEAD",
                           beat=lambda *a: None,
                           last_verify_text="", last_verify_all=f"all scripts: matched=0 differ=1"
                           f"\nMISMATCH src/a.lua live={live} head={head}")


REAL_ROJO_ANSWERS = G.rojo_answers          # read before any test replaces it


@pytest.fixture(autouse=True)
def rojo_up(monkeypatch):
    monkeypatch.setattr(G, "rojo_answers", lambda repo: True)


def test_an_older_commits_copy_is_a_sync_that_is_behind(game):
    g = _g(game, G.fnv1a32_hex(b"return 1\n"))
    assert G.studio_copy_kind(g, g.last_verify_all) == ([], [])


def test_a_copy_nobody_committed_is_an_edit_in_studio(game, monkeypatch):
    g = _g(game, G.fnv1a32_hex(b"return 99 -- typed in Studio\n"))
    assert G.studio_copy_kind(g, g.last_verify_all) == (["src/a.lua"], [])
    monkeypatch.setattr(G, "unmapped_unresolved", lambda *a: [])
    monkeypatch.setattr(G, "rojo_unservable", lambda *a: [])
    err = str(G.stale_studio(g, {"detail": "differ"}, "nothing ran"))
    assert err.startswith(G.STUDIO_EDITED) and "src/a.lua" in err
    assert AH.infra_signature(err) == "studio_edited" and "studio_edited" in AH.OWNER_SIGS
    assert AH.infra_signature(err) not in AH.STUDIO_SYNC_SIGS        # never a Rojo restart
    # the stale text of an older copy still restarts Rojo
    g = _g(game, G.fnv1a32_hex(b"return 1\n"))
    assert AH.infra_signature(str(G.stale_studio(g, {"detail": "d"}, "x"))) == "rojo_stale"


def test_a_sync_that_is_behind_is_never_called_an_edit(game, monkeypatch):
    """Each of these restarted Rojo before, and still does."""
    typed = G.fnv1a32_hex(b"return 99\n")
    g = _g(game, typed)
    assert G.studio_copy_kind(g, g.last_verify_all) == (["src/a.lua"], [])
    # a new test file whose mount the running Rojo has not read: Studio has no copy to edit
    new = f"{g.last_verify_all}\nMISMATCH tests/PT_1_check.lua live=missing head=0a0b0c0d"
    assert G.studio_copy_kind(g, new) == ([], [])
    # another script there is an older commit's: the sync is behind for all of them
    old = G.fnv1a32_hex(b"return 1\n")
    assert G.studio_copy_kind(g, g.last_verify_all + "\n" + _g(game, old).last_verify_all) == ([], [])
    # Rojo is down: Studio may hold a save from before it stopped that nobody committed
    monkeypatch.setattr(G, "rojo_answers", lambda repo: False)
    assert G.studio_copy_kind(g, g.last_verify_all) == ([], [])


def test_rojo_is_asked_on_the_games_own_port(tmp_path, monkeypatch):
    monkeypatch.setattr(G, "rojo_answers", REAL_ROJO_ANSWERS)   # the real one, and only that
    import http.server
    import threading
    srv = http.server.HTTPServer(("127.0.0.1", 0), http.server.SimpleHTTPRequestHandler)
    srv.RequestHandlerClass.log_message = lambda *a: None
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    (tmp_path / "default.project.json").write_text(json.dumps({"servePort": srv.server_port}), encoding="utf-8")
    try:
        assert G.rojo_answers(str(tmp_path)) is True                     # any answer (404 here)
    finally:
        srv.shutdown()
        srv.server_close()
    assert G.rojo_answers(str(tmp_path)) is False


def test_git_that_cannot_say_what_is_not_committed_names_nobody(game, monkeypatch):
    g = _g(game, G.fnv1a32_hex(b"return 99\n"))
    real = g.run_cmd
    g.run_cmd = lambda argv, cwd, t: (128, "fatal") if "status" in argv else real(argv, cwd, t)
    monkeypatch.setattr(G, "unmapped_unresolved", lambda *a: [])
    monkeypatch.setattr(G, "rojo_unservable", lambda *a: [])
    assert AH.infra_signature(str(G.stale_studio(g, {"detail": "d"}, "x"))) == "rojo_stale"


def test_a_working_copy_with_other_bytes_is_the_owners(game, monkeypatch):
    (game / "src" / "a.lua").write_bytes(b"return 2\r\n")
    g = _g(game, G.fnv1a32_hex(b"return 2\r\n"))
    assert G.studio_copy_kind(g, g.last_verify_all) == ([], ["src/a.lua"])
    real = g.run_cmd                                  # git shows no change (core.autocrlf)
    g.run_cmd = lambda argv, cwd, t: (0, "") if "status" in argv else real(argv, cwd, t)
    monkeypatch.setattr(G, "unmapped_unresolved", lambda *a: [])
    monkeypatch.setattr(G, "rojo_unservable", lambda *a: [])
    err = str(G.stale_studio(g, {"detail": "differ"}, "nothing ran"))
    assert err.startswith(G.WORKTREE_BYTES), err
    assert AH.infra_signature(err) == "worktree_bytes" and "worktree_bytes" in AH.OWNER_SIGS


# ---------------------------------------------------------------- changes that are not the sprint's
def _P(scope):
    return SimpleNamespace(adapter=SimpleNamespace(
        describe=lambda tid: SimpleNamespace(scope=scope)))


UNC = (G.UNCOMMITTED + "M src/shared/Strings.lua; ?? src/ui/New.lua; R old.lua -> src/ui/Moved.lua"
       + G.UNCOMMITTED_FIX)


def test_uncommitted_changes_outside_the_sprints_files_go_to_the_owner():
    P = _P(["src/ui/*"])
    assert SC.foreign_uncommitted(P, "T1", "tooling: " + UNC) == ["src/shared/Strings.lua"]
    assert not SC.own_files_stop(P, "T1", UNC)
    text = SC.owner_uncommitted(["src/shared/Strings.lua"])
    assert AH.infra_signature(text) == "foreign_uncommitted" and "foreign_uncommitted" in AH.OWNER_SIGS
    assert AH.plan("studio_calls_error", text)[0] == "foreign_uncommitted"
    assert AH.plan("fast_lane_gate_error", "the studio gate reported ERROR: host.live_hash FAIL; "
                   + text)[0] == "foreign_uncommitted"
    # all of them the sprint's: its session is told, as before
    assert SC.foreign_uncommitted(_P(["src/**", "src/*/*"]), "T1", UNC) == []
    assert SC.own_files_stop(_P(["src/**", "src/*/*"]), "T1", UNC)
    # scope not known: the session, as before
    assert SC.own_files_stop(_P([]), "T1", UNC)


def test_a_stop_cut_short_names_no_half_path_and_the_allow_list_counts(monkeypatch):
    P = _P(["src/ui/*"])
    cut = (G.UNCOMMITTED + "M src/ui/A.lua; M src/ui")                   # the record's limit
    assert SC.uncommitted_paths(cut) == ["src/ui/A.lua"] and SC.foreign_uncommitted(P, "T1", cut) == []
    assert SC.own_files_stop(P, "T1", cut)
    quoted = G.UNCOMMITTED + 'M "src/ui/caf\\303\\251.lua"' + G.UNCOMMITTED_FIX
    assert SC.uncommitted_paths(quoted) == ["src/ui/caf\u00e9.lua"]
    runner = G.UNCOMMITTED + "M tests/GateRunner.lua" + G.UNCOMMITTED_FIX
    from foundry_coordinator import scope
    monkeypatch.setattr(scope, "auto_get", lambda P, k: [])       # a project without that rule
    assert SC.foreign_uncommitted(P, "T1", runner) == ["tests/GateRunner.lua"]
    monkeypatch.setattr(scope, "auto_get", lambda P, k: [{"path": "tests/GateRunner.lua"}])
    monkeypatch.setattr(scope, "rule_pattern", lambda r, tid: r["path"])
    assert SC.foreign_uncommitted(P, "T1", runner) == []


OWNERS = {"foreign_uncommitted": SC.owner_uncommitted([f"src/shared/{'x' * 60}{i}.lua" for i in range(12)]),
          "studio_edited": G.STUDIO_EDITED + ", ".join(f"src/shared/{'x' * 60}{i}.lua" for i in range(8)),
          "worktree_bytes": G.WORKTREE_BYTES + ", ".join(f"src/shared/{'x' * 60}{i}.lua" for i in range(8))}


@pytest.mark.parametrize("sig", sorted(OWNERS))
def test_the_owners_stop_keeps_its_words_and_says_what_to_do(sig):
    """The fast lane's reason is cut twice on its way to the Inbox; rows such as host.live_hash
    in front of it were read as a stale Rojo, and Rojo's restart overwrites the edit."""
    from foundry_coordinator import fast_lane as FL
    rows = [{"id": f"host.live_hash{i}", "result": "FAIL", "required": True, "detail": "y" * 300}
            for i in range(6)]
    v = {"result": "ERROR", "checks": rows, "error": "GateTooling: " + OWNERS[sig]}
    for err in (None, OWNERS[sig]):
        why = ("fast lane: the studio gate reported ERROR (tooling / not ready): "
               + "; ".join(FL.tooling_reasons(v, 4, err)))[:1000]
        assert AH.infra_signature(why) == sig and AH.infra_signature("needs: " + why[:700]) == sig
        assert "The owner " in why[:700] and (SC.CAN_RUN + "src/shared/") in why[:700]
    assert sig in AH.OWNER_FIX and "in Studio, then" not in AH.OWNER_FIX[sig]


# ---------------------------------------------------------------- a carried Lune PASS
def _carried(tmp_path, entry, text):
    cpath = str(tmp_path / "cache.json")
    log = tmp_path / "old.log"
    log.write_text(text, encoding="utf-8")
    lune_cache.put(cpath, "k", {"rev": "a" * 40, "log": str(log), "detail": "d", **entry})
    self = SimpleNamespace(_lune_result=RobloxGameAdapter._lune_result)
    edir = tmp_path / "ev"
    edir.mkdir(exist_ok=True)
    return RobloxGameAdapter._lune_carried(self, "game.lune", r"^LUNE \d+/\d+ PASS[^\r\n]*", "k",
                                           cpath, str(edir), "b" * 40)


def test_a_carried_lune_pass_needs_the_runners_last_line(tmp_path):
    good = "spec says\nLUNE 41/41 PASS (10 ms)\n"
    late_fail = "LUNE 1/1 PASS\n...\nLUNE 40/41 FAIL\n"
    ok = {"result": "PASS", "rule": LUNE_PASS_RULE}
    assert _carried(tmp_path, ok, good).result == "PASS"
    assert _carried(tmp_path, ok, late_fail) is None
    assert _carried(tmp_path, {"result": "PASS"}, good) is None        # stored before the rule


# ---------------------------------------------------------------- the new stop texts
def test_the_new_gate_stops_have_their_advice():
    hung = ("the host half did not finish (rc 124): x. It was stopped at its time limit: often a "
            "loop that never ends, in a changed module or spec. Its last lines: ...")
    assert SC.own_files_stop(_P(["src/**"]), "T1", hung)            # the session is told
    crashed = "the host half did not finish (rc 3): the host half did not finish. Its last lines: ."
    assert AH.infra_signature(crashed) == "gate_step_retry" and "gate_step_retry" in AH.TRANSIENT_SIGS
    assert AH.plan("studio_calls_error", crashed)[0] == "gate_step_retry"
    for t in ("the Studio half's result file is not the one the runner wrote",
              "the bot matches' result file is not the one the runner wrote"):
        assert AH.infra_signature(t) == "gate_step_retry"
    assert AH.infra_signature(hung) != "gate_step_retry"


# ---------------------------------------------------------------- what the check of these fixes found
TYPED = b"return 99 -- typed in Studio\n"


@pytest.mark.parametrize("name", ["My Shop.lua", "a,b.lua", "caf\u00e9.lua"])
def test_an_edit_in_a_script_with_an_unusual_name_is_kept_too(game, monkeypatch, name):
    (game / "src" / name).write_bytes(b"return 2\n")
    git(str(game), "add", "-A")
    git(str(game), "commit", "-q", "-m", "three")
    g = _g(game, "x")
    g.last_verify_all = (f"all scripts: differ=1\nMISMATCH src/{name} live={G.fnv1a32_hex(TYPED)} "
                         f"head={G.fnv1a32_hex(b'return 2' + bytes([10]))}")
    monkeypatch.setattr(G, "rojo_unservable", lambda *a: [])
    err = str(G.stale_studio(g, {"detail": "differ"}, "nothing ran"))
    assert err.startswith(G.STUDIO_EDITED) and f"src/{name}" in err


def test_a_script_studio_lacks_means_the_sync_is_behind_except_one_left_out_on_purpose(game):
    g = _g(game, G.fnv1a32_hex(TYPED))
    gone = g.last_verify_all + "\nUNRESOLVED src/New.lua live=missing"
    assert G.studio_copy_kind(g, gone) == ([], [])
    g.left_out = {"src/New.lua"}                                # the game's places leave it out
    assert G.studio_copy_kind(g, gone) == (["src/a.lua"], [])


def test_every_script_is_read_before_a_file_under_test_counts_as_edited(game, monkeypatch):
    """The files under test differ, so the others were not looked at: one of them is old."""
    g = _g(game, G.fnv1a32_hex(TYPED))
    g.last_verify_text, g.last_verify_all = g.last_verify_all, ""
    old = _g(game, G.fnv1a32_hex(b"return 1\n")).last_verify_all

    def every(cid):
        g.last_verify_all = old
    g.verify_all = every
    monkeypatch.setattr(G, "rojo_unservable", lambda *a: [])
    assert AH.infra_signature(str(G.stale_studio(g, {"detail": "d"}, "x"))) == "rojo_stale"
    g.last_verify_all, g.verify_all = "", lambda cid: 1 / 0       # Studio is gone: what is known
    assert AH.infra_signature(str(G.stale_studio(g, {"detail": "d"}, "x"))) == "studio_edited"


def test_a_track_over_the_owners_file_waits_when_the_file_checks_fail_first():
    from foundry_coordinator import fast_lane as FL
    rows = [{"id": f"host.{x}", "result": "FAIL", "required": True, "detail": "y"}
            for x in ("clean_tree", "live_hash")]
    why = "merge gate: the runner reported ERROR: " + "; ".join(
        FL.tooling_reasons({"result": "ERROR", "checks": rows, "error": "GateTooling: " + UNC}, 2))
    assert "src/shared/Strings.lua" in SC.uncommitted_paths(why)


def test_the_owner_hears_of_the_next_file_and_reads_its_whole_name(tmp_path):
    from tests.coordinator.test_tracks_merge import env as track_env, events as track_events
    c, P, clock, root = track_env(tmp_path)
    c.tracks.create(P, "blender", ["B1"])
    mg, name = c.tracks.merger, "src/shared/" + "x" * 90 + ".lua"
    for f in ("src/A.lua", "src/A.lua", name):
        mg._tooling_fault(P, c.store.track("game", "blender"),
                          "merge Studio batch: B1 tooling error: " + G.STUDIO_EDITED + f)
    notes = [e["detail"] for e in track_events(c, "operator_notice")]
    notes = [n if isinstance(n, dict) else json.loads(n) for n in notes]
    assert sorted(name in n["text"] for n in notes) == [False, True]      # one each, none twice
    assert int((c.store.track("game", "blender")["data"]).get("gate_retries") or 0) == 0


def test_a_passed_run_counts_only_for_the_code_it_played(tmp_path):
    from tests.coordinator.test_tracks_merge import env as track_env, events as track_events
    c, P, clock, root = track_env(tmp_path)
    c.tracks.create(P, "blender", ["B1"])
    mg, head = c.tracks.merger, git(root, "rev-parse", "HEAD")
    batch = {"sprints": [], "results": [{"sprint": "B1", "head": head, "result": "PASS"}]}

    def add(rel):
        p = os.path.join(root, *rel.split("/"))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write("x")
        git(root, "add", rel)
        git(root, "commit", "-q", "-m", rel)
    row = c.store.track("game", "blender")
    add("docs/progress/B1_studio_lines.txt")                     # its own evidence
    assert mg._batch_of_now(P, row, batch) == batch
    add("src/shared/Strings.lua")                                # what the owner committed
    assert mg._batch_of_now(P, row, batch)["results"] == []
    assert c.store.track("game", "blender")["data"]["studio_batch"]["results"] == []
    assert len(track_events(c, "track_studio_batch_again")) == 1


def test_a_sprint_runs_again_once_the_owners_files_are_right(tmp_path):
    from tests.coordinator.test_tracks_merge import env as track_env, events as track_events
    c, P, clock, root = track_env(tmp_path)
    c.approve("game", "T1", [], "victor")
    for _ in range(2):
        c.tick()
    note = os.path.join(root, "src", "Owner File.lua")
    os.makedirs(os.path.dirname(note), exist_ok=True)
    with open(note, "w", encoding="utf-8") as f:
        f.write("return 1\n")
    t = c.store.task("game", "T1")
    why = "the gate: " + SC.owner_uncommitted(["src/Owner File.lua"]) + "; host.live_hash FAIL"
    assert AH.try_heal(c, P, t, S.BLOCKED, {"blocker": why}, "studio_calls_error", {})
    t = c.store.task("game", "T1")
    assert t["state"] == S.BLOCKED and "runs again by itself once they are committed" in t["blocker"]
    clock.t += AH.OWNER_RECHECK_S + 1
    assert AH.step(c, P, t) is True
    t = c.store.task("game", "T1")
    assert t["state"] == S.BLOCKED and "Owner File.lua" in t["data"]["auto_heal"]["last_check"]
    os.remove(note)
    clock.t += AH.OWNER_RECHECK_S + 1
    AH.step(c, P, t)
    assert c.store.task("game", "T1")["state"] != S.BLOCKED
    assert track_events(c, "owner_fixed")


def test_a_working_copy_is_right_when_it_has_heads_bytes(game):
    from foundry_coordinator.adapters.git import Workspace
    P = SimpleNamespace(ws=Workspace(str(game)))
    why = G.WORKTREE_BYTES + "src/a.lua"
    assert AH._files_left(P, "worktree_bytes", why) == []
    (game / "src" / "a.lua").write_bytes(b"return 2\r\n")
    assert AH._files_left(P, "worktree_bytes", why) == ["src/a.lua"]


def test_the_owners_files_are_never_handed_to_the_session(env):  # noqa: F811
    """The check row holds the list cut short, with the sprint's own file first in it."""
    from tests.coordinator.test_fast_lane import drive, events
    err = G.UNCOMMITTED + "; ".join(["M src/a.txt"] * 40) + "; M src/shared/Strings.lua" + G.UNCOMMITTED_FIX
    e = env([{"result": "ERROR", "error": err}, GREEN])
    e.c.approve("game", "T1", [], "victor")
    t = drive(e, lambda t: t["state"] == S.BLOCKED)
    assert AH.infra_signature(t["blocker"]) == "foreign_uncommitted"
    assert "src/shared/Strings.lua" in t["blocker"]
    assert not events(e, "fast_lane_own_files")
    assert not any("Studio gate did not run" in x[2] for x in e.client.log)
