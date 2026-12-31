"""A track whose merge was red and whose sprints were put right on main ends by itself (tracks/settle.py)."""
import os
from types import SimpleNamespace as NS

import pytest

from foundry_coordinator import automation
from foundry_coordinator import states as S
from foundry_coordinator.telemetry import digest_event
from foundry_coordinator.tracks import folders as F
from foundry_coordinator.tracks import settle as ST
from foundry_coordinator.tracks.manager import TrackError
from tests.coordinator.helpers import git
from tests.coordinator.test_track_folders_v414 import Lab
from tests.coordinator.test_tracks_studio_batch import build_track, detail, drive, events, track
from tests.coordinator.test_tracks_studio_batch import env as batch_env  # noqa: F401 (a fixture)

DAY = 86400


def red(lab, name, task, reopened=None, owed=None, old=False, why="merge Studio batch red: row 1 FAIL", **data):
    """A track whose sprint is complete again after its merge's red batch."""
    lab.sprint(name, task, state="failed")
    head = git(lab.root, "rev-parse", "track/" + name)
    did = {"reopened": [task] if reopened is None else reopened, "owed": owed or {}}
    lab.c.store.merge_track_data("game", name, **{
        "failed": {"why": why, "ts": lab.now}, "merge_head": head,
        "studio_batch": {"finished": lab.now, "results": [{"sprint": task, "result": "FAIL"}]},
        **({} if old else {"red_repair": did}), **data})
    lab.c.store.event("game", "", "track_studio_repair", detail={"track": name, **did})
    return head


def state(lab, name="go1"):
    return lab.c.store.track("game", name)["state"]


def settle(lab, seconds=ST.EVERY_S + 1):
    lab.now += seconds
    return ST.tick(lab.c, lab.P)


def said_of(lab):
    return [x for x in map(detail, lab.events("self_heal")) if x["action"] == "tracks finished"]


@pytest.fixture
def lab(tmp_path):
    return Lab(tmp_path)


def test_the_whole_way_red_repaired_and_the_folder_goes(batch_env):  # noqa: F811
    c, P, clock, root, _ = batch_env([{"result": "FAIL"}, {"result": "PASS"}], with_suites=("B2",))
    c.lead = c.lead or NS(enabled=lambda P_: True)
    if hasattr(c.lead, "settings"):
        c.lead.enabled = lambda P_: True
    build_track(c, P)
    drive(c, clock, lambda: track(c)["state"] == "failed")
    assert track(c)["data"]["red_repair"] == {"reopened": ["B2"], "owed": {}}        # kept by what fails the track after it
    folder, branch = track(c)["worktree"], git(root, "rev-parse", "track/blender")
    assert os.path.isdir(folder)
    drive(c, clock, lambda: c.store.task("game", "B2")["state"] == S.IMPLEMENTING)
    clock.t += DAY
    c.tick()
    assert track(c)["state"] == "failed"                             # not before it is repaired
    drive(c, clock, lambda: track(c)["state"] == "merged")
    assert c.store.task("game", "B2")["state"] == S.COMPLETE
    d = track(c)["data"]
    assert d["settled"]["sprints"] == ["B2"] and d["settled"]["by"] == "coordinator" and not d.get("delivered")
    assert not events(c, "track_merged") and len(events(c, "track_settled")) == 1
    assert os.path.isdir(folder)                                     # the switch is off
    drive(c, clock, lambda: bool(events(c, "self_heal")), step=61)
    automation.set_live(P, "clean_sprint_folders", True)
    clock.t += DAY
    for _ in range(4):
        F.tick(c, P, start=lambda fn, args: fn(*args))
    assert not os.path.exists(folder), F.view(c, P)
    assert git(root, "rev-parse", "track/blender") == branch


@pytest.mark.parametrize("old", [False, True], ids=["now", "from before the update"])
def test_it_ends_and_its_folder_goes(lab, old):
    head = red(lab, "go1", "B1", old=old)
    folder = lab.c.store.track("game", "go1")["worktree"]
    assert lab.look()["go1"]["go"] is False
    assert settle(lab) == ["go1"]
    row = lab.c.store.track("game", "go1")
    assert (row["state"], row["merged_sha"]) == ("merged", head)
    lab.on()
    lab.step()
    lab.step(F.SETTLE_S + 1)
    assert not os.path.exists(folder) and git(lab.root, "rev-parse", "track/go1") == head


def test_the_look_at_the_folders_comes_soon_after_it(lab):
    red(lab, "go1", "B1")
    lab.on()
    lab.step()
    lab.step(F.SETTLE_S + 1)                                         # looked: the next look is tomorrow
    folder = lab.c.store.track("game", "go1")["worktree"]
    assert os.path.isdir(folder)
    settle(lab)
    lab.step(F.AGAIN_S + 1)
    assert not os.path.exists(folder)


def test_a_folder_that_is_gone_is_no_error(lab):
    red(lab, "go1", "B1", old=True)
    folder = lab.c.store.track("game", "go1")["worktree"]
    git(lab.root, "worktree", "remove", "--force", folder)
    assert settle(lab) == ["go1"]
    lab.on()
    lab.step()
    lab.step(F.SETTLE_S + 1)
    assert not lab.events("track_folder_not_removed") and not lab.events("warning")


def test_a_branch_that_is_gone_goes_by_the_merged_commit(lab):
    red(lab, "go1", "B1")
    git(lab.root, "worktree", "remove", "--force", lab.c.store.track("game", "go1")["worktree"])
    git(lab.root, "branch", "-D", "track/go1")
    assert settle(lab) == ["go1"]


def test_a_new_commit_on_its_branch_keeps_it(lab):
    red(lab, "go1", "B1")
    git(lab.c.store.track("game", "go1")["worktree"], "commit", "-q", "--allow-empty", "-m", "more")
    assert settle(lab) == [] and state(lab) == "failed"
    git(lab.root, "merge", "-q", "--no-edit", "track/go1")
    assert settle(lab) == []                                         # asked again only after an hour
    assert settle(lab, ST.AGAIN_S) == ["go1"]


@pytest.mark.parametrize("data", [
    {"why": "gate red: tests failed"},
    {"why": "merge Studio batch red: row 1 FAIL", "reopened": []},
    {"candidate": {"head": "x"}},
    {"studio_batch": {}},
    {"merge_head": None},
    {"delivered": {"by": "t"}},
], ids=["another reason", "not reopened", "a candidate", "no batch", "never merged", "the owner's mark"])
def test_what_stays_as_it_is(lab, data):
    red(lab, "go1", "B1", **data)
    assert settle(lab) == [] and state(lab) == "failed"


@pytest.mark.parametrize("now", [S.QUEUED, S.IMPLEMENTING, S.BLOCKED, S.CANCELLED, S.FAILED])
def test_a_sprint_that_is_not_complete(lab, now):
    red(lab, "go1", "B1")
    lab.c.store.x("UPDATE tasks SET state=? WHERE task_id='B1'", (now,))
    assert settle(lab) == [] and state(lab) == "failed"
    why = lab.look()["go1"]["why"]
    assert ("Retry the merge" in why) if now == S.CANCELLED else ("goes by itself when B1 is complete" in why)


def test_another_sprint_of_the_track_is_still_open(lab):
    red(lab, "go1", "B1")
    lab.c.approve("game", "B2", [], "t")
    lab.c.store.update_track("game", "go1", sprints=["B1", "B2"])
    assert settle(lab) == []
    assert "when B2 is complete" in lab.look()["go1"]["why"]


def test_one_that_is_owed_waits_for_the_sprint_that_verifies_it(lab):
    red(lab, "go1", "B1", reopened=[], owed={"B1": "B2"})
    assert settle(lab) == []
    lab.c.approve("game", "B2", [], "t")
    assert settle(lab) == [] and "when B2 is complete" in lab.look()["go1"]["why"]
    lab.c.store.x("UPDATE tasks SET state=? WHERE task_id='B2'", (S.COMPLETE,))
    done = "INSERT INTO transitions (project_id, task_id, from_state, to_state, ts, evidence) VALUES ('game','B2','CLOSING','COMPLETE',?,'{}')"
    lab.c.store.x(done, (lab.now - DAY,))                            # it had finished before that merge: nobody looked since
    assert settle(lab) == [] and "Retry the merge" in lab.look()["go1"]["why"]
    lab.c.store.x(done, (lab.now + 1,))
    assert settle(lab) == ["go1"]


def test_one_repaired_on_a_lane_waits_until_that_lane_is_on_main(lab):
    red(lab, "go1", "B1")
    git(lab.root, "branch", "track/go1r")
    lab.c.store.add_track("game", "go1r", "parallel", str(lab.tmp / "go1r"), "track/go1r", "", [], ["B1"], "t")
    lab.c.store.update_track("game", "go1r", state="running")
    lab.c.store.x("UPDATE queue SET track='go1r' WHERE task_id='B1'")
    assert settle(lab) == []
    lab.c.store.update_track("game", "go1r", state="merged")
    assert settle(lab) == ["go1"]


def test_a_track_that_ran_on_a_slot_ends_too_and_nothing_is_asked_of_the_slot(lab, monkeypatch):
    """A lane is brought home before its merge: `was_host`."""
    monkeypatch.setattr(lab.c.tracks, "_lane_agent", lambda host: pytest.fail("asked the slot"))
    red(lab, "go1", "B1", was_host="slot-9")
    assert settle(lab) == ["go1"]


def test_not_while_its_folder_is_being_removed(lab, monkeypatch):
    red(lab, "go1", "B1")
    monkeypatch.setattr(F, "removing", lambda c, pid: "go1")
    assert settle(lab) == []


def test_a_merge_asked_for_before_and_after(lab):
    red(lab, "go1", "B1")
    lab.c.tracks.merger.request(lab.P, "go1", "t")
    assert settle(lab) == [] and state(lab) == "merging"
    lab.c.store.update_track("game", "go1", state="failed")
    assert settle(lab) == []                                         # what the last batch said is gone with the new merge
    red(lab, "go2", "B2")
    assert settle(lab) == ["go2"]
    with pytest.raises(TrackError, match="already merged"):
        lab.c.tracks.merger.request(lab.P, "go2", "t")


def test_a_few_in_a_round_and_one_line_for_all(lab):
    for i, name in enumerate(["go1", "go2", "go3", "go4"]):
        red(lab, name, ["B1", "A1", "T1", "X1"][i], old=True)
    assert len(settle(lab)) == ST.ROUND and not said_of(lab)
    assert ST.tick(lab.c, lab.P) == []                               # not in every pass
    lab.c.__dict__.pop("_settle")                                    # a restart in the middle
    assert len(settle(lab)) == 1 and not said_of(lab)
    for _ in range(3):
        assert settle(lab) == []
    said = said_of(lab)
    assert len(said) == 1 and said[0]["reason"] == \
        "4 tracks ended, all sprints done and on main; the folders can go: go1, go2, go3, go4"
    assert digest_event("self_heal", said[0])
    one = [e for e in lab.c.store.events("game", 200) if e["kind"] == "track_settled"]
    assert len(one) == 4 and not any(digest_event("track_settled", detail(e["detail"])) for e in one)


def test_a_stop_in_the_middle_neither_repeats_the_line_nor_loses_a_name(lab, monkeypatch):
    for name, task in (("go1", "B1"), ("go2", "A1")):
        red(lab, name, task)
    real, broken = lab.c.store.set_meta, {"on": True}

    def set_meta(key, value):
        if key == ST._key("game") and broken["on"]:
            raise RuntimeError("stopped here")
        return real(key, value)
    monkeypatch.setattr(lab.c.store, "set_meta", set_meta)
    with pytest.raises(RuntimeError):
        settle(lab)
    assert state(lab) == state(lab, "go2") == "failed" and not lab.events("track_settled")       # all of it or nothing
    broken["on"] = False
    lab.c.__dict__.pop("_settle")
    assert settle(lab) == ["go1", "go2"]
    broken["on"] = True                                             # and at the line itself
    with pytest.raises(RuntimeError):
        settle(lab)
    assert not said_of(lab)
    broken["on"] = False
    lab.c.__dict__.pop("_settle")
    settle(lab)
    settle(lab)
    assert [x["tracks"] for x in said_of(lab)] == [["go1", "go2"]]


def test_a_merge_or_a_stop_that_comes_during_the_look_is_kept(lab, monkeypatch):
    red(lab, "go1", "B1")

    def held(c, P, row):
        c.store.update_track("game", "go1", state="stopped")          # another process
        return True
    monkeypatch.setattr(ST, "_held", held)
    assert settle(lab) == [] and state(lab) == "stopped" and not lab.events("track_settled")


def test_git_is_asked_for_three_at_most_and_an_odd_one_stops_no_other(lab, monkeypatch):
    for name, task in (("go1", "B1"), ("go2", "A1"), ("go3", "T1"), ("go4", "X1")):
        red(lab, name, task)
    lab.c.store.x("UPDATE queue SET track='' WHERE task_id='X1'")
    asked, real = [], lab.c.tracks.delivered

    def delivered(P, t):
        asked.append(t["task_id"])
        if t["task_id"] == "B1":
            raise RuntimeError("odd")
        return real(P, t)
    monkeypatch.setattr(lab.c.tracks, "delivered", delivered)
    assert settle(lab) == ["go2", "go3"] and asked == ["B1", "A1", "T1"]
    assert settle(lab) == ["go4"]
    lab.c.store.x("UPDATE tasks SET state=? WHERE task_id='B1'", (S.QUEUED,))
    asked.clear()
    settle(lab, ST.AGAIN_S)
    assert asked == []                                               # the records say it waits: git is not asked


def test_git_that_does_not_answer_ends_nothing(lab, monkeypatch):
    red(lab, "go1", "B1")
    monkeypatch.setattr(ST, "_held", lambda *a: (_ for _ in ()).throw(OSError("no git")))
    assert settle(lab) == [] and state(lab) == "failed"


def test_the_coordinators_own_pass_does_it_and_the_status_says_it(lab):
    red(lab, "go1", "B1")
    lab.c.tracks.tick(lab.P)                                         # no track is live: it looks all the same
    row = next(r for r in lab.c.tracks.status(lab.P)["tracks"] if r["name"] == "go1")
    assert row["state"] == "merged" and row["merge"]["settled"]["sprints"] == ["B1"]


def test_the_list_says_what_releases_one_that_failed_otherwise(lab):
    red(lab, "go1", "B1", why="gate red: tests failed")
    why = lab.look()["go1"]["why"]
    assert why.startswith("its merge failed (gate red: tests failed)") and "Already on main" in why
