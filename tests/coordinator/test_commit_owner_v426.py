"""v0.181.426: the question whose commit it is comes only when the records leave a doubt, and the
sprint waits for its answer. The coordinator's own commits of every sprint count after a sprint was
opened again; a commit that was on main before a merge brought it into a track is main's; a Lead
session's end is read where the session worked."""

import json
import time
from types import SimpleNamespace

import pytest

from foundry_coordinator import bookkeeping as BK
from foundry_coordinator import decision_policy as DP
from foundry_coordinator import states as S
from foundry_coordinator.lead import LeadManager
from tests.coordinator.helpers import (by_task, coordinator, git, make_repo, run_until,
                                       write_profile)
from tests.coordinator.test_commit_owner_v368 import (TASKS, TRAILER, _asked, _commit,  # noqa: F401
                                                      _files, ws)
from tests.coordinator.test_lead_manager import env  # noqa: F401


def _event(ws, tid, sha):
    ws.store.event("game", tid, "coordinator_commit", detail={"kind": "x", "sha": sha})


def test_a_coordinator_commit_of_another_sprint_is_known_from_the_events(ws):
    _commit(ws.root, "src/a.txt", "T1: work")
    sha = _commit(ws.root, "docs/gate.md", "T2: gate lines (coordinator)")
    ws.session("T1", "s1", ws.base, sha)
    assert _files(ws) == ["docs/gate.md", "src/a.txt"]
    ws.store.event("game", "T2", "coordinator_commit_failed", detail={"sha": sha})
    ws.store.x("INSERT INTO events (event_id, ts, project_id, task_id, kind, detail) VALUES "
               "('broken', 1, 'game', 'T2', 'coordinator_commit', '{not json')")
    assert _files(ws) == ["docs/gate.md", "src/a.txt"]
    _event(ws, "T2", sha)
    assert _files(ws) == ["src/a.txt"]


@pytest.mark.parametrize("how", ["repair", "reopen"])
def test_a_sprint_opened_again_keeps_the_coordinators_commits(tmp_path, how):
    root, _ = make_repo(tmp_path, "game", TASKS)
    c = coordinator(tmp_path, [write_profile(tmp_path, "game", root, publish="none")],
                    {"game": by_task({})})
    c.approve("game", "T1", [], "owner")
    c.store.merge_data("game", "T1", **{BK.KEY: ["a" * 40], "findings": ["old"]})
    c.store.x("UPDATE tasks SET state=? WHERE task_id='T1'",
              (S.COMPLETE if how == "repair" else S.CANCELLED,))
    if how == "repair":
        c.repair_reopen("game", "T1", [], "lead_manager", "track t merge", "fix row X")
    else:
        c.reopen("game", "T1", [], "owner")
    data = c.store.task("game", "T1")["data"]
    assert data[BK.KEY] == ["a" * 40] and not data.get("findings")


# ---- main merged into a track -----------------------------------------------------------------

def _merged(ws, rel="docs/owner.md", msg="docs: my note" + TRAILER, own=True):
    """Track `side` of T1 forks, main gets the owner's commit, a session merges main in."""
    git(ws.root, "checkout", "-q", "-b", "side")
    work = _commit(ws.root, "src/a.txt", "T1: work")
    git(ws.root, "checkout", "-q", "main")
    theirs = _commit(ws.root, rel, msg)
    git(ws.root, "checkout", "-q", "side")
    hidden = _commit(ws.root, "src/Secret.lua", "docs: also mine" + TRAILER) if own else ""
    git(ws.root, "merge", "-q", "-m", "T1: take main in", "main")
    tip = ws.P.ws.head()
    ws.session("T1", "s1", work, tip, track="side")
    return SimpleNamespace(work=work, theirs=theirs, hidden=hidden, tip=tip)


def _landed(ws, *spans):
    ws.store.add_track("game", "side", "side", str(ws.root), "side", ws.base, [], ["T1"],
                       "test")
    ws.store.update_track("game", "side", data={"ff_spans": [list(x) for x in spans]})


def _foreign(ws, m):
    got = BK.foreign(ws.store, ws.P, ws.t(), ws.base, m.tip,
                     {x: "" for x in (m.theirs, m.hidden) if x})
    return m.theirs in got, bool(m.hidden) and m.hidden in got


def test_what_main_held_before_the_track_landed_is_mains(ws):
    m = _merged(ws)
    assert _foreign(ws, m) == (False, False)                    # no record of the landing
    _landed(ws, (m.theirs, m.tip))
    git(ws.root, "checkout", "-q", "main")
    git(ws.root, "merge", "-q", "--ff-only", "side")
    assert _foreign(ws, m)[0] is True
    rows, _whole = BK.disputed(ws.store, ws.P, ws.t(), ws.base, m.tip,
                               ["docs/owner.md", "src/Secret.lua"])
    assert not any(sha == m.theirs for sha, _s, _f in rows)


def test_a_commit_the_track_itself_landed_before_is_not_mains(ws):
    """Its first landing put the session's commit on main; the second landing's start holds it."""
    m = _merged(ws)
    _landed(ws, (m.theirs, m.tip))
    git(ws.root, "commit", "-q", "--allow-empty", "-m", "T1: more")
    ws.store.update_track("game", "side", data={"ff_spans": [[m.theirs, m.tip],
                                                             [m.tip, ws.P.ws.head()]]})
    r = BK._Range(ws.store, ws.P, ws.t(), ws.base, ws.P.ws.head())
    assert r.came_in("side") == {m.theirs}


def test_a_commit_of_main_that_changes_the_sprints_own_file_stays_a_question(ws):
    m = _merged(ws, rel="src/a.txt.bak", own=False)
    _landed(ws, (m.theirs, m.tip))
    r = lambda: BK._Range(ws.store, ws.P, ws.t(), ws.base, m.tip)                   # noqa: E731
    assert r().came_in("side") == {m.theirs}
    ws.P.adapter.describe = lambda tid: SimpleNamespace(scope=["src/a.txt*"])
    assert r().came_in("side") == set() and _foreign(ws, m) == (False, False)
    ws.P.adapter.describe = lambda tid: 1 / 0                    # its list cannot be read
    assert r().came_in("side") == set()


def test_a_file_granted_later_does_not_make_an_older_commit_the_sprints(ws):
    """The allow-list granted the file at the scope check, because main's commit had changed it."""
    m = _merged(ws, rel="tools/build.py", own=False)
    _landed(ws, (m.theirs, m.tip))
    ws.P.adapter.describe = lambda tid: SimpleNamespace(scope=["src/a.txt", "tools/build.py"])
    made = float(git(ws.root, "log", "-1", "--format=%ct", m.theirs).strip())
    ask = lambda: _foreign(ws, m)[0]                                                # noqa: E731
    data = lambda **kw: ws.store.merge_data("game", "T1", **kw)                     # noqa: E731
    assert ask() is False                                        # nothing says the file came later
    grant = {"path": "tools/build.py", "commit": "c" * 40, "actor": "policy:scope_auto_approve"}
    data(scope_start=["src/a.txt"], scope_grants=[{**grant, "ts": made + 60}])
    assert ask() is True
    data(scope_grants=[{**grant, "ts": made - 60}])              # it was the sprint's when it was made
    assert ask() is False
    data(scope_grants=[{**grant, "ts": made - 60}, {**grant, "ts": made + 60}])
    assert ask() is False                                        # the first grant counts
    data(scope_grants=[{**grant, "ts": made + 60, "commit": ""}])  # the list had the line already
    assert ask() is False
    data(scope_start=["src/a.txt", "tools/build.py"], scope_grants=[{**grant, "ts": made + 60}])
    assert ask() is False                                        # on its list from the start


def test_whose_history_a_commit_has_is_read_once(ws, monkeypatch):
    m = _merged(ws)
    git(ws.root, "checkout", "-q", "-b", "gone", ws.base)
    lost = _commit(ws.root, "src/x.txt", "T1: lost")
    git(ws.root, "checkout", "-q", "side")
    real, asked = ws.P.ws.is_ancestor, []
    monkeypatch.setattr(ws.P.ws, "is_ancestor", lambda a, b: asked.append((a, b)) or real(a, b))
    r = BK._Range(ws.store, ws.P, ws.t(), ws.base, m.tip)
    known = [ws.base, m.work, m.theirs, m.hidden, m.tip]
    for a in known + [lost]:
        for b in known:
            assert r.is_anc(a, b) is real(a, b), (a, b)
    assert r.is_anc(ws.base, lost) is True and r.is_anc(m.work, lost) is False      # another history
    assert r.is_anc(m.work, "d" * 40) is False and real(m.work, "d" * 40) is False  # git has it no more
    assert r._met(m.tip, m.theirs) == {m.theirs} and r._met(lost, m.tip) == set()
    assert asked == []
    monkeypatch.setattr(ws.P.ws, "run", lambda *a, **k: 1 / 0)   # it cannot be read: each pair is asked
    BK._HISTORY.clear()
    r._anc = {}
    assert r.is_anc(ws.base, m.tip) is True and asked == [(ws.base, m.tip)]


def test_on_the_track_what_main_holds_now_is_mains(ws, tmp_path):
    """Before the landing: the merge brought it in, and main's own checkout still has it."""
    main = tmp_path / "main"
    m = _merged(ws)
    git(ws.root, "worktree", "add", "-q", str(main), "main")
    ws.store.add_track("game", "side", "side", str(ws.root), "side", ws.base, [], ["T1"],
                       "test")
    ws.P.profile.__dict__.update(track="side", main_workspace=str(main))
    assert _foreign(ws, m) == (True, False)
    # a sprint that took main in without a merge has main's commits in its own line: a question
    git(ws.root, "reset", "-q", "--hard", m.theirs)
    r = BK._Range(ws.store, ws.P, ws.t(), ws.base, m.theirs)
    assert r.came_in("side") == set()
    ws.P.profile.__dict__["main_workspace"] = str(tmp_path / "gone")
    assert BK._Range(ws.store, ws.P, ws.t(), ws.base, m.tip).came_in("side") == set()


def test_a_session_on_main_does_not_get_that_rule(ws):
    """Only the sessions of the track: one that had main's checkout may have made the commit."""
    m = _merged(ws)
    _landed(ws, (m.theirs, m.tip))
    ws.session("T1", "s0", ws.base, m.theirs, track="")
    assert _foreign(ws, m)[0] is False


# ---- where a Lead session ended ---------------------------------------------------------------

def test_a_lead_sessions_end_is_read_in_its_own_checkout(ws, monkeypatch):
    L, T = LeadManager(ws.c), ws.c.tracks
    side = SimpleNamespace(profile=SimpleNamespace(track="side"),
                           ws=SimpleNamespace(head=lambda: "side-head"))
    monkeypatch.setattr(ws.store, "track", lambda pid, name: {"name": name} if name == "side"
                        else None)

    def project(P, row):
        assert row["name"] == "side"
        return side
    monkeypatch.setattr(T, "track_project", project)
    main = ws.P.ws.head()
    monkeypatch.setattr(L, "_release_locks", lambda *a: None)
    monkeypatch.setattr(L, "_upd", lambda *a, **k: None)
    ends = {}
    for sid, track, P in (("a", "side", ws.P), ("b", "side", side), ("c", "", ws.P),
                          ("d", "gone", ws.P), ("e", None, ws.P)):
        ws.session("T1", sid, ws.base, role="lead", **({} if track is None else {"track": track}))
        monkeypatch.setattr(L, "_action", lambda key: {"detail": {"session_id": key}})
        L._end_session(P, sid, "closed")
        ends[sid] = ws.store.session(sid)["data"]["end_head"]
    assert ends == {"a": "side-head", "b": "side-head", "c": main, "d": "", "e": main}


# ---- the question has no time limit -----------------------------------------------------------

def test_the_question_waits_for_its_answer(tmp_path, monkeypatch):
    c, root, row = _asked(tmp_path, monkeypatch)
    assert row["recommended"] is None and row["deadline_ts"] is None
    assert not row["recommendation"] and "stop the task" in row["options"]
    later = time.time() + 90 * 86400
    # one asked by an earlier version still carries a time limit
    c.store.x("UPDATE decisions SET recommended=?, deadline_ts=1, timeout_minutes=3 WHERE "
              "decision_id=?", (json.dumps(DP.PARK), row["decision_id"]))
    assert DP.due(c.store, later) == []
    DP.sweep(c, force=True)
    assert c.obligations.decision(row["decision_id"])["status"] == "open"
    c.decision_answer("game", "T1", row["decision_id"], BK.NOT_OURS, actor="owner",
                      channel="control")
    assert c.obligations.decision(row["decision_id"])["status"] == "answered"


def test_the_lead_gets_the_question(tmp_path, monkeypatch):
    c, root, row = _asked(tmp_path, monkeypatch)
    sent = []
    monkeypatch.setattr(c, "_lead_on", lambda P: True)
    monkeypatch.setattr(c, "_lead_from_wait", lambda P, t, ds: sent.extend(ds))
    c.tick()
    assert [d["decision_id"] for d in sent] == [row["decision_id"]]


def test_other_questions_keep_their_time_limit():
    P = SimpleNamespace(profile=SimpleNamespace(automation={"decision_timeout_minutes": 3}),
                        id="game")
    kw = ({"recommended": DP.PARK}, [BK.NOT_OURS, DP.PARK], DP.PARK)
    assert DP.meta(P, BK.OWNER_KIND, *kw)["recommended"] is None
    assert DP.meta(P, "implementer_blocked", *kw)["recommended"] == json.dumps(DP.PARK)


# ---- a sprint that waits holds nobody up ------------------------------------------------------

def _seats(c, tid):
    return c.store.holds("game", tid)


def test_the_next_sprint_runs_while_the_question_is_open(tmp_path, monkeypatch):
    """The waiting sprint gives the checkout, its lane and its seat to the next one and goes on
    where it was when the answer comes, also hours later."""
    c, root, row = _asked(tmp_path, monkeypatch)
    state = lambda tid: c.store.task("game", tid)["state"]                          # noqa: E731
    assert state("T1") == S.BLOCKED and _seats(c, "T1") == []
    c.clock = lambda: time.time() + 6 * 3600                     # nobody answers for six hours
    c.approve("game", "T2", [], "owner")
    assert run_until(c, lambda: state("T2") == S.COMPLETE, limit=40), c.store.task("game", "T2")
    assert (root / "src" / "c.txt").exists()
    assert state("T1") == S.BLOCKED and _seats(c, "T1") == []
    assert c.obligations.decision(row["decision_id"])["status"] == "open"
    c.decision_answer("game", "T1", row["decision_id"], BK.NOT_OURS, actor="owner",
                      channel="control")
    assert run_until(c, lambda: state("T1") == S.COMPLETE, limit=40), c.store.task("game", "T1")
    assert len([s for s in c.store.sessions("game", "T1") if s["role"] == "implementer"]) == 1
    assert (root / "docs" / "owner.md").read_text() == "mine"


def test_a_waiting_sprint_has_no_claim_on_the_main_checkout(tmp_path, monkeypatch):
    c, root, row = _asked(tmp_path, monkeypatch)
    P, t = c.projects["game"], c.store.task("game", "T1")
    assert c._main_pause_is_automatic(P, t) is False
    # (a question that answers itself in a moment keeps the place, as before)
    c.store.x("UPDATE decisions SET deadline_ts=? WHERE decision_id=?",
              (c.clock() + 60, row["decision_id"]))
    assert c._main_pause_is_automatic(P, t) is True


# ---- a Lead that cannot settle it leaves it to the owner --------------------------------------

def test_a_lead_that_gives_up_asks_no_second_question(env):  # noqa: F811
    """Its own question would carry a time limit whose default stops the sprint."""
    from tests.coordinator import test_lead_manager as LM
    c, O = env["c"], env["c"].obligations
    c.store.update_task("game", "T1", state=S.VERIFYING, blocker="")
    did = O.open_decision("game", "T1", BK.OWNER_KIND, "Is this T1's work?",
                          evidence={"commits": ["a" * 40]},
                          options=[BK.NOT_OURS, BK.OURS, DP.PARK], blocks=["T1"])
    c._lc_wait(env["P"], LM.task(env), [did], "whose commit this is", S.VERIFYING,
               {"verification_id": "v1"})
    c._lead_from_wait(env["P"], LM.task(env), [O.decision(did)])
    case = env["lm"].case(LM.task(env)["data"]["recovery_case"])
    env["replies"].append(LM.reply(LM.report("ask_victor", "external")))
    case = LM.drive(env, case, lambda x: x["state"] not in ("DIAGNOSING", "DEFERRED"))
    assert case["state"] == "CANCELLED" and "the review judges it" in case["outcome"]
    assert [d["decision_id"] for d in O.active_decisions("game", "T1")] == [did]
    assert O.decision(did)["options"] == [BK.NOT_OURS, BK.OURS, DP.PARK]
    note = [a for a in env["lm"].actions(case["case_id"]) if a["kind"] == "left_to_owner"]
    assert len(note) == 1 and note[0]["detail"]["note"]
    # no other case for the same question: the Lead is not asked again and again
    c._lead_detach(env["P"], LM.task(env), "the case is over")
    c._lead_from_wait(env["P"], LM.task(env), [O.decision(did)])
    t = LM.task(env)
    assert not t["data"].get("recovery_case") and t["state"] == S.BLOCKED
    DP.sweep(c, force=True)
    assert O.decision(did)["status"] == "open"
