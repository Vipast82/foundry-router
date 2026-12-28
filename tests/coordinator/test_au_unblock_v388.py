"""v0.181.388: things that held a running project back.

- A case that closes leaves none of its lead calls "started" (the client's safe point read such
  a row as a lead session in flight for ever).
- A track's first checkout gets an hour, and a folder that is whole is taken instead of failing.
- A persona's context limit in the coding client's config follows the router.
- The tool sources the owner allows reach the slot's checkout.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
from types import SimpleNamespace

import pytest

from foundry_client import components as CC
from foundry_coordinator import context_window as CW
from foundry_coordinator import slot_pool as SP
from foundry_coordinator import slots as SL
from foundry_coordinator import studio_calls as SC
from foundry_coordinator.adapters.foundry import FoundryClient
from foundry_coordinator.tracks import manager as TM
from foundry_coordinator.tracks.manager import TrackError
from tests.coordinator.helpers import (by_task, coordinator, git, make_repo, run_until,
                                       write_ok, write_profile)
from tests.coordinator.test_lead_manager import env as lead_env  # noqa: F401
from tests.coordinator.test_lead_manager import open_case, task

LEAD_KINDS = ("lead_call", "repair_session", "track_repair")


@pytest.fixture(autouse=True)
def _no_router_cache():
    CW._ROUTER.clear()
    yield
    CW._ROUTER.clear()


# ------------------------------------------------------------------ b. a closed case's calls

def _open_calls(lm, case_id):
    return [a for a in lm.actions(case_id)
            if a["kind"] in LEAD_KINDS and a["status"] in ("started", "uncertain")]


def _in_flight(e):
    c = sqlite3.connect(f"file:{e['c'].store.path}?mode=ro", uri=True)
    try:
        return CC._lead_busy(c)
    finally:
        c.close()


def test_a_cancelled_case_leaves_no_call_started(lead_env):  # noqa: F811
    e, lm = lead_env, lead_env["lm"]
    case = open_case(e)
    for _ in range(4):                    # start, bind, prompt: the call is in flight
        case = lm.step(e["P"], task(e), case)
    assert _open_calls(lm, case["case_id"]) and _in_flight(e) == ["1 lead session(s) in flight"]
    # an older call of the same kind that never got a session (the row that was found)
    lm._act(case, "lead_call", status="started", detail={"phase": "created"}, op_key="old-call")
    assert len(_open_calls(lm, case["case_id"])) == 2
    lm._project = lambda c, P=None: None           # the project is not known to this process
    lm.cancel(case["case_id"], "operator unblock")
    assert lm.case(case["case_id"])["state"] == "CANCELLED"
    assert _open_calls(lm, case["case_id"]) == []
    left = [a for a in lm.actions(case["case_id"]) if a["kind"] == "lead_call"]
    assert {a["status"] for a in left} == {"failed"}
    assert all("closed with its case" in (a["result"] or "") for a in left)
    assert _in_flight(e) == []


def test_a_resolved_case_leaves_no_call_started(lead_env):  # noqa: F811
    e, lm = lead_env, lead_env["lm"]
    case = open_case(e)
    for _ in range(4):
        case = lm.step(e["P"], task(e), case)
    assert _open_calls(lm, case["case_id"])
    lm.resolve(case["case_id"], "the gallery passes")
    assert lm.case(case["case_id"])["state"] == "RESOLVED"
    assert _open_calls(lm, case["case_id"]) == [] and _in_flight(e) == []


def test_a_row_that_outlived_its_case_is_not_counted_by_the_client(lead_env):  # noqa: F811
    """The row as it was found on the running system: its case cancelled, the row still
    "started". The client reads the coordinator's own tables."""
    e, lm = lead_env, lead_env["lm"]
    case = open_case(e)
    for _ in range(4):
        case = lm.step(e["P"], task(e), case)
    lm._settle_calls = lambda *a, **k: None        # as releases before this one left it
    lm._project = lambda c, P=None: None
    lm.cancel(case["case_id"], "operator unblock")
    assert _open_calls(lm, case["case_id"])                        # the stale row is there
    assert _in_flight(e) == []                                     # and holds nothing back


# ------------------------------------------------------------------ c. a track's first checkout

TASKS = [
    {"id": "T1", "title": "main sprint", "spec": "Write src/a.txt.", "scope": ["src/a.txt"]},
    {"id": "A1", "title": "audio sprint", "spec": "Write docs/a.txt.", "scope": ["docs/a.txt"],
     "tags": ["needs:audio"]},
]
KILO = """{
  // the project's coding-client config: model limits per persona
  "provider": {"foundry": {"models": {
    "PERSONA": {"limit": {"context": 200000, "output": 8192}},
    "Other-Persona": {"limit": {"context": 123456, "output": 4096}}
  }}},
  "mcp": {}
}
"""


def tenv(tmp_path, kilo='{"mcp": {}}\n'):
    root, _ = make_repo(tmp_path, "game", TASKS, extra_files={
        "kilo.jsonc": kilo, "big/one.txt": "1\n", "big/two.txt": "2\n"})
    prof = write_profile(tmp_path, "game", root, extra="\n[automation]\nmax_agents = 2\n",
                         publish="none", review=False)
    c = coordinator(tmp_path, [prof], {"game": by_task({
        "T1": write_ok("src/a.txt"), "A1": write_ok("docs/a.txt")})})
    return c, c.projects["game"], root


def _spy(monkeypatch, on_add):
    real, seen = TM._git, []

    def fake(cwd, *args, check=True, timeout=300):
        if args[:2] == ("worktree", "add"):
            seen.append(timeout)
            return on_add(lambda: real(cwd, *args, check=check, timeout=timeout), args)
        return real(cwd, *args, check=check, timeout=timeout)
    monkeypatch.setattr(TM, "_git", fake)
    return seen


def test_the_first_checkout_of_a_track_gets_an_hour(tmp_path, monkeypatch):
    c, P, root = tenv(tmp_path)
    seen = _spy(monkeypatch, lambda run, args: run())
    c.tracks.create(P, "audio", ["A1"], actor="victor")
    assert seen == [TM.WORKTREE_ADD_TIMEOUT_S] and TM.WORKTREE_ADD_TIMEOUT_S >= 3600


def test_a_checkout_that_outlived_the_limit_is_taken_when_it_is_whole(tmp_path, monkeypatch):
    c, P, root = tenv(tmp_path)

    def late(run, args):
        run()                                              # git finished the work ...
        raise subprocess.TimeoutExpired(["git"], 1)        # ... after the wait had ended
    _spy(monkeypatch, late)
    row = c.tracks.create(P, "audio", ["A1"], actor="victor")
    assert row["branch"] == "track/audio" and c.store.track("game", "audio")
    assert os.path.isfile(os.path.join(row["worktree"], "big", "one.txt"))


def test_a_checkout_that_was_cut_short_is_not_taken(tmp_path, monkeypatch):
    c, P, root = tenv(tmp_path)

    def nothing(run, args):
        raise subprocess.TimeoutExpired(["git"], 1)
    _spy(monkeypatch, nothing)
    with pytest.raises(TrackError) as ei:
        c.tracks.create(P, "audio", ["A1"], actor="victor")
    assert "did not finish in 60 minutes" in str(ei.value)
    assert c.store.track("game", "audio") is None


def _made_by_hand(root, name="audio"):
    """A track folder that an earlier start made and whose row was never written."""
    path = os.path.join(root, ".tracks", name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    git(root, "worktree", "add", "-q", "-b", f"track/{name}", path)
    return path


def test_a_second_start_takes_a_folder_that_is_whole(tmp_path):
    c, P, root = tenv(tmp_path)
    path = _made_by_hand(root)
    row = c.tracks.create(P, "audio", ["A1"], actor="victor")
    assert os.path.realpath(row["worktree"]) == os.path.realpath(path)


def test_a_folder_with_nothing_but_missing_files_is_finished_and_taken(tmp_path):
    c, P, root = tenv(tmp_path)
    path = _made_by_hand(root)
    os.remove(os.path.join(path, "big", "one.txt"))
    os.remove(os.path.join(path, "big", "two.txt"))
    c.tracks.create(P, "audio", ["A1"], actor="victor")
    assert open(os.path.join(path, "big", "two.txt"), encoding="utf-8").read() == "2\n"


def test_a_folder_with_missing_and_changed_files_is_refused(tmp_path):
    c, P, root = tenv(tmp_path)
    path = _made_by_hand(root)
    os.remove(os.path.join(path, "big", "one.txt"))
    with open(os.path.join(path, "big", "two.txt"), "w", encoding="utf-8") as f:
        f.write("someone's work\n")
    for _ in range(2):                                      # every start says the same
        with pytest.raises(TrackError) as ei:
            c.tracks.create(P, "audio", ["A1"], actor="victor")
        assert "is not whole (1 file(s) missing, and it holds changed files)" in str(ei.value)
    assert c.store.track("game", "audio") is None
    assert open(os.path.join(path, "big", "two.txt"), encoding="utf-8").read() == "someone's work\n"


def test_a_file_missing_from_the_folder_counts_whatever_the_index_says(tmp_path):
    """Staged and then gone from the folder (git says "AD" or "MD"): not a whole checkout, and
    not one to finish by force either."""
    c, P, root = tenv(tmp_path)
    path = _made_by_hand(root)
    with open(os.path.join(path, "big", "two.txt"), "w", encoding="utf-8") as f:
        f.write("staged work\n")
    git(path, "add", "big/two.txt")
    os.remove(os.path.join(path, "big", "two.txt"))
    with pytest.raises(TrackError) as ei:
        c.tracks.create(P, "audio", ["A1"], actor="victor")
    assert "is not whole (1 file(s) missing, and it holds changed files)" in str(ei.value)
    assert git(path, "status", "--porcelain").startswith("MD")          # nothing was reset


def test_a_git_that_takes_too_long_is_said_as_a_track_error(tmp_path, monkeypatch):
    c, P, root = tenv(tmp_path)
    _made_by_hand(root)
    real = TM._git

    def slow(cwd, *args, check=True, timeout=300):
        if args[:1] == ("status",):
            raise subprocess.TimeoutExpired(["git"], timeout)
        return real(cwd, *args, check=check, timeout=timeout)
    monkeypatch.setattr(TM, "_git", slow)
    with pytest.raises(TrackError) as ei:
        c.tracks.create(P, "audio", ["A1"], actor="victor")
    assert "did not finish reading" in str(ei.value)


def test_a_folder_git_is_still_writing_is_refused(tmp_path):
    c, P, root = tenv(tmp_path)
    path = _made_by_hand(root)
    gd = git(path, "rev-parse", "--absolute-git-dir")
    open(os.path.join(gd, "index.lock"), "w").close()
    with pytest.raises(TrackError) as ei:
        c.tracks.create(P, "audio", ["A1"], actor="victor")
    assert "still writing" in str(ei.value) and c.store.track("game", "audio") is None
    os.remove(os.path.join(gd, "index.lock"))
    assert c.tracks.create(P, "audio", ["A1"], actor="victor")["name"] == "audio"


def test_a_folder_on_another_branch_is_refused(tmp_path):
    c, P, root = tenv(tmp_path)
    path = _made_by_hand(root)
    git(path, "checkout", "-q", "--detach")
    with pytest.raises(TrackError) as ei:
        c.tracks.create(P, "audio", ["A1"], actor="victor")
    assert "is not a finished checkout of track/audio" in str(ei.value)


# ------------------------------------------------------------------ f. the context limit

def _limits(path, persona):
    from foundry_automation import jsonc
    data = jsonc.parse(open(path, encoding="utf-8").read())
    return data["provider"]["foundry"]["models"][persona]["limit"]


def _lenv(tmp_path):
    c, P, root = tenv(tmp_path)
    persona = P.profile.persona("implementer", "T1")
    path = os.path.join(root, "kilo.jsonc")
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(KILO.replace("PERSONA", persona))
    return c, P, root, persona, path


def _router(P, answer):
    calls = []

    def persona_limits(persona):
        calls.append(persona)
        if isinstance(answer, Exception):
            raise answer
        return answer
    P.foundry.persona_limits = persona_limits
    return calls


def test_the_adapter_reads_the_limits_the_router_gives(monkeypatch):
    f = FoundryClient("http://127.0.0.1:1", "k")
    answers = iter([{"limits": {"context": 1000000, "output": 64000}},
                    {"limits": {"context": 262144, "output": None}},
                    {"exists": True},                               # an older router
                    {"limits": None},                               # a figure that moves: none given
                    {"limits": {"context": 0, "output": 5}},
                    {"limits": {"context": "many"}},
                    None])                                          # not reachable
    monkeypatch.setattr(f, "persona_info", lambda persona, client="": next(answers))
    assert f.persona_limits("P") == {"context": 1000000, "output": 64000}
    assert f.persona_limits("P") == {"context": 262144, "output": 0}
    for _ in range(5):
        assert f.persona_limits("P") is None


def test_the_file_follows_the_router_and_keeps_everything_else(tmp_path):
    c, P, root, persona, path = _lenv(tmp_path)
    assert CW.ceiling(P, persona) == int((200000 - 8192) * 0.95)        # as the file said
    calls = _router(P, {"context": 1000000, "output": 64000})
    done = CW.follow_router(P, persona)
    assert done == {"path": path, "context": [200000, 1000000], "output": [8192, 64000]}
    text = open(path, encoding="utf-8").read()
    assert "// the project's coding-client config: model limits per persona" in text
    assert _limits(path, persona) == {"context": 1000000, "output": 64000}
    assert _limits(path, "Other-Persona") == {"context": 123456, "output": 4096}
    assert CW.ceiling(P, persona) == int((1000000 - 64000) * 0.95)      # no early handoff now
    assert not os.path.exists(path + ".limits.tmp")
    # a second look writes nothing, and the router is asked once in ten minutes
    assert CW.follow_router(P, persona) is None and calls == [persona]


def test_the_file_goes_down_too_when_the_router_serves_less(tmp_path):
    c, P, root, persona, path = _lenv(tmp_path)
    _router(P, {"context": 131072, "output": 0})
    done = CW.follow_router(P, persona)
    assert done["context"] == [200000, 131072] and done["output"] == [8192, 8192]
    assert _limits(path, persona) == {"context": 131072, "output": 8192}   # no cap given: kept


@pytest.mark.parametrize("answer", [None, {}, {"context": 0}, RuntimeError("router away")])
def test_no_answer_from_the_router_leaves_the_file_alone(tmp_path, answer):
    c, P, root, persona, path = _lenv(tmp_path)
    before = open(path, encoding="utf-8").read()
    _router(P, answer)
    assert CW.follow_router(P, persona) is None
    assert open(path, encoding="utf-8").read() == before


def test_a_persona_the_file_does_not_name_gets_no_limit(tmp_path):
    c, P, root, persona, path = _lenv(tmp_path)
    before = open(path, encoding="utf-8").read()
    _router(P, {"context": 1000000, "output": 64000})
    assert CW.follow_router(P, "Not-In-The-File") is None
    assert open(path, encoding="utf-8").read() == before


def test_nothing_that_rewrites_the_file_puts_the_older_value_back(tmp_path):
    """The agents' permissions are written again by kilo_config.plan; the limit it finds stays."""
    from foundry_coordinator import kilo_config as KC
    c, P, root, persona, path = _lenv(tmp_path)
    _router(P, {"context": 1000000, "output": 64000})
    CW.follow_router(P, persona)
    out = KC.plan(open(path, encoding="utf-8").read(), {}, root)
    from foundry_automation import jsonc
    data = jsonc.parse(out["text"])
    assert data["provider"]["foundry"]["models"][persona]["limit"] == {
        "context": 1000000, "output": 64000}


def _reloads(P):
    seen = []
    P.client.dispose = lambda directory: seen.append(directory) or True
    return seen


def _events(c, kind):
    return [e for e in c.store.events("game", 200) if e["kind"] == kind]


def test_a_new_session_reads_the_new_limit(tmp_path):
    c, P, root, persona, path = _lenv(tmp_path)
    _router(P, {"context": 1000000, "output": 64000})
    seen = _reloads(P)
    c._limits_follow_router(P, "T1", persona)
    assert _limits(path, persona)["context"] == 1000000
    assert seen == [P.profile.workspace]
    ev = _events(c, "context_limit_updated")
    assert len(ev) == 1 and ev[0]["detail"]["context"] == [200000, 1000000]
    assert ev[0]["detail"]["reloaded"] is True and ev[0]["detail"]["persona"] == persona
    c._limits_follow_router(P, "T1", persona)               # nothing to do the next time
    assert seen == [P.profile.workspace] and len(_events(c, "context_limit_updated")) == 1


def test_the_reload_waits_while_another_session_works_in_the_folder(tmp_path):
    c, P, root, persona, path = _lenv(tmp_path)
    _router(P, {"context": 1000000, "output": 64000})
    seen = _reloads(P)
    c.store.add_session("s-busy", "game", "T1", "r1", "reviewer", "review", 1, "kilo", "p",
                        {"directory": P.profile.workspace})
    c.store.update_session("s-busy", status="busy")
    c._limits_follow_router(P, "T1", persona)
    assert _limits(path, persona)["context"] == 1000000 and seen == []       # written, not reloaded
    ev = _events(c, "context_limit_updated")[0]["detail"]
    assert ev["reloaded"] is False and "1 session(s) work in this folder" in ev["reload_waits"]
    c._limits_follow_router(P, "T1", persona)
    assert seen == []                                                       # still at work
    c.store.update_session("s-busy", status="ended", ended_ts=1.0)
    c._limits_follow_router(P, "T1", persona)
    assert seen == [P.profile.workspace] and len(_events(c, "context_limit_reloaded")) == 1
    c._limits_follow_router(P, "T1", persona)
    assert seen == [P.profile.workspace]                                    # once


def test_a_session_in_another_folder_does_not_hold_the_reload(tmp_path):
    c, P, root, persona, path = _lenv(tmp_path)
    _router(P, {"context": 1000000, "output": 64000})
    seen = _reloads(P)
    c.store.add_session("s-lane", "game", "A1", "r1", "implementer", "impl", 1, "kilo", "p",
                        {"directory": os.path.join(root, ".tracks", "audio")})
    c.store.update_session("s-lane", status="busy")
    c.store.add_session("s-new", "game", "T1", "r1", "implementer", "impl", 1, "kilo", "p",
                        {"directory": P.profile.workspace})                 # made, never prompted
    c._limits_follow_router(P, "T1", persona)
    assert seen == [P.profile.workspace]


@pytest.mark.parametrize("role", ["helper", "lead"])
def test_a_helper_or_a_lead_at_work_in_the_folder_holds_the_reload(tmp_path, role):
    """Their sessions stay "created" in the store for as long as they work."""
    c, P, root, persona, path = _lenv(tmp_path)
    _router(P, {"context": 1000000, "output": 64000})
    seen = _reloads(P)
    c.store.add_session("s-side", "game", "T1", "r1", role, role, 1, "kilo", "p", {})
    c._limits_follow_router(P, "T1", persona)
    assert seen == [] and _limits(path, persona)["context"] == 1000000
    c.store.update_session("s-side", status="ended", ended_ts=2.0)
    c._limits_follow_router(P, "T1", persona)
    assert seen == [P.profile.workspace]


def test_a_row_that_can_no_longer_be_a_session_does_not_hold_the_reload(tmp_path):
    """Nothing ends a subagent's own row, and a helper that never ran in the coding client has
    no folder: neither holds the reload for ever."""
    c, P, root, persona, path = _lenv(tmp_path)
    _router(P, {"context": 1000000, "output": 64000})
    seen = _reloads(P)
    ws = P.profile.workspace
    # a subagent of a session that has ended
    c.store.add_session("s-parent", "game", "T1", "r1", "implementer", "impl", 1, "kilo", "p",
                        {"directory": ws})
    c.store.update_session("s-parent", status="ended", ended_ts=5.0)
    c.store.add_session("s-kid", "game", "T1", "r1", "helper", "impl", 1, "kilo", "p",
                        {"parent": "s-parent", "directory": ws})
    # a helper call that never was a session of the coding client
    c.store.add_session("s-direct", "game", "T1", "r1", "helper", "helper", 1, "foundry-direct",
                        "p", {})
    # a row left "created" two days ago
    c.store.add_session("s-old", "game", "T1", "r1", "lead", "lead_call", 1, "kilo", "p", {})
    c.store.x("UPDATE sessions SET created_ts = created_ts - 2 * 86400 WHERE session_id='s-old'")
    assert c._sessions_in_folder(P) == 0
    # a helper unit of that ended session is still at work: it counts until its own row ends
    c.store.add_session("s-unit", "game", "T1", "r1", "helper", "helper", 1, "kilo", "p",
                        {"parent": "s-parent", "unit": "u1"})
    assert c._sessions_in_folder(P) == 1
    c._limits_follow_router(P, "T1", persona)
    assert seen == []
    c.store.update_session("s-unit", status="ended", ended_ts=7.0)
    assert c._sessions_in_folder(P) == 0
    # a subagent of a session that still works does hold it
    c.store.add_session("s-live", "game", "T1", "r2", "implementer", "impl", 2, "kilo", "p",
                        {"directory": ws})
    c.store.update_session("s-live", status="busy")
    c.store.add_session("s-kid2", "game", "T1", "r2", "helper", "impl", 2, "kilo", "p",
                        {"parent": "s-live", "directory": ws})
    assert c._sessions_in_folder(P) == 2
    c.store.update_session("s-live", status="ended", ended_ts=6.0)
    assert c._sessions_in_folder(P) == 0
    c._limits_follow_router(P, "T1", persona)
    assert seen == [ws]


def test_a_reload_the_client_did_not_take_is_owed_still(tmp_path):
    c, P, root, persona, path = _lenv(tmp_path)
    _router(P, {"context": 1000000, "output": 64000})
    answers = [False, True]
    tries = []
    P.client.dispose = lambda directory: tries.append(directory) or answers[len(tries) - 1]
    c._limits_follow_router(P, "T1", persona)
    ev = _events(c, "context_limit_updated")[0]["detail"]
    assert ev["reloaded"] is False and ev["reload_waits"] == "the client did not take the reload"
    c._limits_follow_router(P, "T1", persona)
    assert len(tries) == 2 and len(_events(c, "context_limit_reloaded")) == 1


def test_a_leads_own_session_starts_with_the_routers_limit_too(lead_env):  # noqa: F811
    e, lm = lead_env, lead_env["lm"]
    asked = []
    e["c"]._limits_follow_router = lambda P, tid, persona: asked.append((tid, persona))
    case = open_case(e)
    for _ in range(4):
        case = lm.step(e["P"], task(e), case)
    assert e["P"].client.starts and len(asked) == 1
    assert asked[0][0] == "T1" and asked[0][1]


def test_a_fault_in_it_never_stops_the_lead(lead_env):  # noqa: F811
    e, lm = lead_env, lead_env["lm"]
    e["c"]._limits_follow_router = lambda *a: 1 / 0
    case = open_case(e)
    for _ in range(4):
        case = lm.step(e["P"], task(e), case)
    assert len(e["P"].client.starts) == 1


def test_a_superseded_case_leaves_no_call_started(lead_env):  # noqa: F811
    e, lm = lead_env, lead_env["lm"]
    case = open_case(e)
    for _ in range(4):
        case = lm.step(e["P"], task(e), case)
    # an older call that never got a session: only the case's own settling reaches it
    lm._act(case, "lead_call", status="started", detail={"phase": "created"}, op_key="old-call")
    assert len(_open_calls(lm, case["case_id"])) == 2
    other = open_case(e, reason="a different blocker entirely", failed_checks=["au.other"])
    assert other["case_id"] != case["case_id"]
    assert lm.case(case["case_id"])["state"] == "CANCELLED"
    assert _open_calls(lm, case["case_id"]) == []


def test_a_failed_reload_is_tried_again_and_never_stops_the_start(tmp_path):
    c, P, root, persona, path = _lenv(tmp_path)
    _router(P, {"context": 1000000, "output": 64000})
    tries = []

    def dispose(directory):
        tries.append(directory)
        if len(tries) == 1:
            raise RuntimeError("the agent server is away")
        return True
    P.client.dispose = dispose
    c._limits_follow_router(P, "T1", persona)
    assert "the agent server is away" in _events(c, "context_limit_updated")[0]["detail"]["reload_waits"]
    c._limits_follow_router(P, "T1", persona)
    assert len(tries) == 2 and len(_events(c, "context_limit_reloaded")) == 1


def test_a_tracks_session_sets_the_main_file_too(tmp_path):
    """A track's file is made from the main checkout's: with only the track's file put right,
    the next rewrite of the track's file would carry the older value back."""
    c, P, root, persona, path = _lenv(tmp_path)
    row = c.tracks.create(P, "audio", ["A1"], actor="victor")
    TP = c.tracks.track_project(P, row)
    tpath = os.path.join(row["worktree"], "kilo.jsonc")
    with open(tpath, "w", encoding="utf-8", newline="\n") as f:
        f.write(KILO.replace("PERSONA", persona))
    _router(P, {"context": 1000000, "output": 64000})
    seen = _reloads(P)
    c._limits_follow_router(TP, "A1", persona)
    assert _limits(tpath, persona)["context"] == 1000000
    assert _limits(path, persona)["context"] == 1000000
    assert [os.path.realpath(x) for x in seen] == [os.path.realpath(row["worktree"])]
    c._limits_follow_router(P, "T1", persona)               # the main checkout's own next session
    assert [os.path.realpath(x) for x in seen][-1] == os.path.realpath(root) and len(seen) == 2


def test_a_lane_on_another_machine_is_left_alone(tmp_path):
    c, P, root, persona, path = _lenv(tmp_path)
    calls = _router(P, {"context": 1000000, "output": 64000})
    prof = SimpleNamespace(**{**P.profile.__dict__})
    prof.__dict__["_track_row"] = {"data": {"host": "slot-9"}}
    c._limits_follow_router(SimpleNamespace(id="game", profile=prof, client=P.client,
                                            foundry=P.foundry), "A1", persona)
    assert calls == [] and _limits(path, persona)["context"] == 200000


def test_a_sprint_starts_with_the_limit_the_router_serves(tmp_path):
    """Through the engine's own start: the file is right before the session is made."""
    c, P, root, persona, path = _lenv(tmp_path)
    _router(P, {"context": 1000000, "output": 64000})
    at_start = []
    real = P.client.start_session

    def start_session(**kw):
        at_start.append(_limits(path, persona)["context"])
        return real(**kw)
    P.client.start_session = start_session
    c.approve("game", "T1", [], "victor")
    assert run_until(c, lambda: at_start)
    assert at_start[0] == 1000000
    assert _events(c, "context_limit_updated")[0]["detail"]["persona"] == persona


# ------------------------------------------------------------------ g. the owner's tool sources

def test_tool_sources_are_owner_repo_names_and_nothing_else():
    assert SL.tool_sources(["Lune-Org/lune", "bad name", "a/b/c", "x/y; rm -rf /", "",
                            None, "lune-org/lune", "Example-Org/StyLua"]) == \
        "lune-org/lune example-org/stylua"
    assert SL.tool_sources("rojo-rbx/rojo, a/b\n$(id)/x") == "rojo-rbx/rojo a/b"
    assert SL.tool_sources(None) == "" and SL.tool_sources([]) == ""


def test_the_slots_refusal_is_said_in_words():
    said = SL.tools_refusal("slot-checkout: fetch\nSLOT-TOOLS new source: evil/tool other/one\n")
    assert "evil/tool other/one" in said and "slot_tool_sources" in said
    assert "stays on its commit" in said
    assert "could not be read" in SL.tools_refusal(
        'SLOT-TOOLS a line under [tools] in rokit.toml could not be read as name = "owner/repo@version"')
    assert SL.tools_refusal("SLOT-CHECKOUT abc OK") == "" and SL.tools_refusal("") == ""


def _gate_args():
    return SimpleNamespace(container="c", slot_repo="/home/studio/work/crash", head="abc123",
                           task="T1", checkout_timeout=60, pipeline=["pipeline"], foundry="/f",
                           path_prefix="", worktree="C:/w")


def test_the_gate_hands_the_owners_sources_to_the_slot(monkeypatch, capsys):
    calls = []

    def docker(c, script, timeout=None, stdout=None):
        calls.append(script)
        return subprocess.CompletedProcess([], 8, b"SLOT-TOOLS new source: evil/tool\n")
    monkeypatch.setattr(SL, "_docker", docker)
    monkeypatch.setenv("FOUNDRY_SLOT_PROJECT", "crash")
    monkeypatch.setenv(SL.TOOLS_ENV, "lune-org/lune  Bad;Thing a/b")
    assert SL._run_gate(_gate_args(), {"host": "", "container": "c"}) == 3
    assert calls[0] == "slot-checkout abc123 --expect-project crash --tool-sources 'lune-org/lune a/b'"
    out = capsys.readouterr().out
    assert "SLOT FAIL: the game's rokit.toml pins a tool from a source the slot has not used " \
           "(evil/tool)" in out and "slot_tool_sources" in out


def test_the_gate_command_is_as_before_when_no_source_is_allowed(monkeypatch):
    calls = []
    monkeypatch.setattr(SL, "_docker", lambda c, s, timeout=None, stdout=None: calls.append(s)
                        or subprocess.CompletedProcess([], 1, b""))
    monkeypatch.setenv("FOUNDRY_SLOT_PROJECT", "crash")
    monkeypatch.delenv(SL.TOOLS_ENV, raising=False)
    SL._run_gate(_gate_args(), {"host": "", "container": "c"})
    assert calls[0] == "slot-checkout abc123 --expect-project crash"


def test_the_projects_setting_reaches_the_gates_process(tmp_path):
    c, P, root = tenv(tmp_path)
    assert SC.slot_tools_env(P, {"id": "slot-1"}) == {}                       # none set
    P.profile.raw.setdefault("automation", {})["slot_tool_sources"] = ["Lune-Org/lune", "no good"]
    from foundry_coordinator import automation
    automation._CACHE.clear()                       # the profile changed under the cached table
    assert SC.slot_tools_env(P, {"id": "slot-1"}) == {SL.TOOLS_ENV: "lune-org/lune"}
    assert SC.slot_tools_env(P, None) == {}                                   # no slot: no word


def test_a_reseed_hands_the_owners_sources_to_the_slot_and_says_a_refusal(monkeypatch):
    from foundry_coordinator import slotkeep as SK
    seen = []

    def run(argv, timeout=None):
        s = " ".join(argv)
        seen.append(s)
        if "slot-checkout" in s:
            return 8, "slot-checkout: fetch\nSLOT-TOOLS new source: evil/tool"
        return 0, "ok container"
    monkeypatch.setattr(SK, "_run", run)
    monkeypatch.setattr(SK, "lease", lambda *a, **k: True)
    monkeypatch.setattr(SK, "keep_fresh", lambda *a, **k: {"ok": True})
    box = {"tool_sources": "lune-org/lune a/b"}
    SP._reseed_work({"id": "slot-1", "container": "c", "host": "studio@h"}, "crash", "C:/w",
                    "main", box)
    co = [s for s in seen if "slot-checkout" in s]
    assert co and "--expect-project crash --tool-sources" in co[0] and "lune-org/lune a/b" in co[0]
    assert box["error"].startswith("slot-checkout: the game's rokit.toml pins a tool from a "
                                   "source the slot has not used (evil/tool)")


def test_the_setting_has_a_default_a_text_and_a_field(tmp_path):
    from foundry_automation import schema
    assert schema.AUTOMATION_DEFAULTS["slot_tool_sources"] == []
    assert "owner/repo" in schema._AUTO_DESC["slot_tool_sources"]
    f = schema.find_field("automation.slot_tool_sources")
    assert f is not None and f.to_json()["type"] == "list"
    c, P, root = tenv(tmp_path)
    from foundry_coordinator.automation import get as auto_get
    assert auto_get(P, "slot_tool_sources") == []


def test_the_setting_is_saved_and_comes_back(client):
    """Through the server, as the page sends it."""
    hdr = {"X-Foundry-Automation": "1", "X-Foundry-Actor": "a"}
    url = "/admin/api/automation/projects/animaluprising/"
    d = client.get(url + "draft").json()
    d["doc"].setdefault("settings", {}).setdefault("automation", {}).update(
        slot_tool_sources=["lune-org/lune", "a/b"])
    r = client.put(url + "draft", json={"doc": d["doc"], "etag": d["etag"]}, headers=hdr)
    assert r.status_code == 200, r.text
    got = client.get(url + "draft").json()["doc"]["settings"]["automation"]
    assert got["slot_tool_sources"] == ["lune-org/lune", "a/b"]
    assert "automation.slot_tool_sources" in {
        c["path"] for c in client.get(url + "diff").json()["changes"]}
