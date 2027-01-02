"""A planned track whose sprints were all done elsewhere ends by itself, or is named (tracks/settle.py)."""
import json
import os
import shutil
import subprocess

import pytest

from foundry_coordinator import slotkeep as SK
from foundry_coordinator import states as S
from foundry_coordinator.telemetry import digest_detail, digest_event
from foundry_coordinator.tracks import folders as F
from foundry_coordinator.tracks import settle as ST
from tests.coordinator.helpers import git
from tests.coordinator.test_track_folders_v414 import Lab
from tests.coordinator.test_tracks_studio_batch import detail

OLD = ST.YOUNG_S + 600               # the clock here starts before the tracks are made, and making them takes its time


@pytest.fixture
def lab(tmp_path):
    lab = Lab(tmp_path)
    with open(os.path.join(lab.root, ".git", "info", "exclude"), "a") as f:
        f.write("\nkilo.jsonc*\nopencode.json*\n")              # as a real project ignores them
    return lab


def done(lab, task, state=S.COMPLETE):
    if not lab.c.store.task("game", task):
        lab.c.approve("game", task, [], "t")
    lab.c.store.x("UPDATE tasks SET state=? WHERE project_id='game' AND task_id=?", (state, task))


def planned(lab, name="go1", task="B1", state=S.COMPLETE, **data):
    row = lab.c.tracks.create(lab.P, name, [task], actor="t")
    if state:
        done(lab, task, state)
    if data:
        lab.c.store.merge_track_data("game", name, **data)
    return row


def look(lab, seconds=OLD):
    lab.now += seconds
    return ST.tick(lab.c, lab.P)


def row(lab, name="go1"):
    return lab.c.store.track("game", name)


def commit(wt):
    with open(os.path.join(wt, "new.txt"), "w") as f:
        f.write("x")
    git(wt, "add", "-A")
    git(wt, "commit", "-q", "-m", "left here")


def heals(lab, action):
    return [x for x in map(detail, lab.events("self_heal")) if x["action"] == action]


def test_it_ends_frees_its_slot_and_its_folder_goes(lab):
    wt = planned(lab, slot="slot-3")["worktree"]
    assert not SK.idle(lab.c, lab.P, "slot-3")
    assert look(lab, 60) == [] and row(lab)["state"] == "planned"          # just made
    lab.c.tracks.tick(lab.P)
    lab.now += OLD
    lab.c.tracks.tick(lab.P)
    r = row(lab)
    assert r["state"] == "merged" and r["data"]["settled"]["elsewhere"] is True, r["data"]
    assert SK.idle(lab.c, lab.P, "slot-3")
    look(lab, ST.EVERY_S + 1)
    said = heals(lab, "tracks finished")
    assert [x["tracks"] for x in said] == [["go1"]] and "go1" in said[0]["reason"]
    git(wt, "checkout", "-q", "kilo.jsonc")                      # tracked in this small project alone
    lab.on()
    lab.step()
    lab.step(F.SETTLE_S + 1)
    assert not os.path.exists(wt) and git(lab.root, "rev-parse", "track/go1")


def test_a_branch_and_a_folder_that_are_gone_are_no_error(lab):
    wt = planned(lab)["worktree"]
    git(lab.root, "worktree", "remove", "--force", wt)
    git(lab.root, "branch", "-D", "track/go1")
    assert look(lab) == ["go1"] and not row(lab)["merged_sha"]


@pytest.mark.parametrize("state", [None, S.QUEUED, S.FAILED, S.CANCELLED])
def test_a_sprint_that_is_not_complete_keeps_it(lab, state):
    planned(lab, state=state)
    assert look(lab) == [] and row(lab)["state"] == "planned" and not row(lab)["data"].get("leftover")


def test_a_sprint_that_belongs_to_it_or_to_a_lane_still_at_work_keeps_it(lab):
    planned(lab)
    lab.c.store.x("UPDATE queue SET track='go1' WHERE project_id='game' AND task_id='B1'")
    assert lab.c.store.task_track("game", "B1") == "go1" and look(lab) == []
    lab.c.tracks.create(lab.P, "go2", ["B2"], actor="t")
    lab.c.store.update_track("game", "go2", state="running")
    lab.c.store.x("UPDATE queue SET track='go2' WHERE project_id='game' AND task_id='B1'")
    assert look(lab) == [] and row(lab)["state"] == "planned"


@pytest.mark.parametrize("how", ["commit", "file"])
def test_work_that_is_not_on_main_is_named_every_week_and_never_ended(lab, how):
    wt = planned(lab, slot="slot-3")["worktree"]
    if how == "commit":
        commit(wt)
    else:
        with open(os.path.join(wt, "new.txt"), "w") as f:
            f.write("x")
    assert look(lab) == []
    r = row(lab)
    assert r["state"] == "planned" and os.path.isfile(os.path.join(wt, "new.txt"))
    assert ("1 commit" if how == "commit" else "1 file") in r["data"]["leftover"]["what"]
    assert SK.idle(lab.c, lab.P, "slot-3")                       # Studio's slot is not kept for it
    for _ in range(3):
        look(lab, 86400)
    assert len(heals(lab, "track needs a look")) == 1
    look(lab, 5 * 86400)
    said = heals(lab, "track needs a look")
    assert len(said) == 2 and "go1" in said[0]["reason"]
    view = next(t for t in lab.c.tracks.status(lab.P)["tracks"] if t["name"] == "go1")
    assert view["merge"]["leftover"]["what"] == r["data"]["leftover"]["what"]


def test_named_and_then_put_right_it_ends(lab):
    commit(planned(lab)["worktree"])
    look(lab)
    git(lab.root, "merge", "-q", "--no-edit", "track/go1")
    assert look(lab) == ["go1"] and "leftover" not in row(lab)["data"]


def test_named_and_its_sprint_open_again_it_holds_its_slot(lab):
    commit(planned(lab, slot="slot-3")["worktree"])
    look(lab)
    done(lab, "B1", S.QUEUED)
    look(lab, 61)
    assert "leftover" not in row(lab)["data"] and not SK.idle(lab.c, lab.P, "slot-3")


def test_an_agent_lane_waits_for_its_slot_and_keeps_its_hold(lab):
    wt = planned(lab, slot="slot-3", host="slot-3")["worktree"]
    tm, key = lab.c.tracks, ("game", "go1")
    assert look(lab) == [] and not row(lab)["data"].get("leftover")        # the slot was not seen
    commit(wt)
    lab.now += OLD
    tm._fetch_out[key], tm._fetched[key] = {"ok": True}, lab.now
    assert ST.tick(lab.c, lab.P) == []
    assert row(lab)["data"]["leftover"] and not SK.idle(lab.c, lab.P, "slot-3")
    git(lab.root, "merge", "-q", "--no-edit", "track/go1")
    lab.now += OLD
    assert ST.tick(lab.c, lab.P) == []                                     # that look is old
    lab.now += OLD
    tm._fetch_out[key], tm._fetched[key] = {"ok": True}, lab.now
    assert ST.tick(lab.c, lab.P) == ["go1"] and SK.idle(lab.c, lab.P, "slot-3")


def test_commits_in_the_folder_that_its_branch_does_not_have_are_seen(lab):
    wt = planned(lab)["worktree"]
    git(wt, "checkout", "-q", "--detach")
    commit(wt)
    assert look(lab) == [] and "1 commit in its folder" in row(lab)["data"]["leftover"]["what"]


@pytest.mark.parametrize("files,ends", [([], True), ([("??", "a.txt", "")], False), (None, False)])
def test_a_lanes_folder_on_the_slot_is_asked(lab, monkeypatch, files, ends):
    from foundry_coordinator import lane_fetch as LF
    planned(lab, slot="slot-3", host="slot-3", remote_worktree="/w/go1")
    monkeypatch.setattr(lab.c.tracks, "_workspace", lambda P, r: None)

    def rows(ws):
        if files is None:
            raise OSError("no route")
        return files
    monkeypatch.setattr(LF, "dirty_rows", rows)
    lab.now += OLD
    lab.c.tracks._fetch_out[("game", "go1")], lab.c.tracks._fetched[("game", "go1")] = {"ok": True}, lab.now
    assert (ST.tick(lab.c, lab.P) == ["go1"]) is ends
    assert bool(row(lab)["data"].get("leftover")) is (files not in ([], None))


def test_a_start_from_another_process_leaves_no_mark_of_an_end(lab):
    planned(lab)
    lab.c.store.merge_track_data("game", "go1", settled={"elsewhere": True}, leftover={"what": "x"})
    lab.c.tracks.start(lab.P, "go1")
    d = row(lab)
    assert d["state"] == "running" and not {"settled", "leftover"} & set(d["data"])


def test_a_track_that_starts_during_the_look_goes_on(lab, monkeypatch):
    planned(lab)
    real = ST._left

    def left(c, P, r):
        c.store.update_track("game", "go1", state="running")
        return real(c, P, r)
    monkeypatch.setattr(ST, "_left", left)
    assert look(lab) == [] and row(lab)["state"] == "running"


def test_the_digest_prints_both_lines(lab):
    planned(lab)
    commit(planned(lab, "go2", "B2")["worktree"])
    look(lab)
    look(lab, 61)
    evs = [e for e in lab.c.store.events("game", 200) if e["kind"] == "self_heal"]
    text = " ".join(str(digest_detail(e["detail"])) for e in evs if digest_event(e["kind"], e["detail"]))
    assert "go1" in text and "go2" in text


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_the_tracks_page_says_both(tmp_path):
    from pathlib import Path

    import foundry_router
    ui = (Path(foundry_router.__file__).parent / "ui/static/automation.html").read_text(encoding="utf-8")
    rows = "".join(x + "\n" for x in ui.splitlines() if "${m.leftover" in x or "${m.settled" in x)
    f = tmp_path / "t.js"
    f.write_text("const esc = s => String(s ?? ''), at = (t, m) => `" + rows + "`.replace(/<[^>]*>/g, ' ').replace(/\\s+/g, ' ').trim();\n" + """
console.log(JSON.stringify([at({state: "planned"}, {leftover: {what: "1 commit on its branch is not on main"}}), at({state: "running"}, {leftover: {what: "x"}}),
  at({state: "merged"}, {settled: {elsewhere: true, sprints: ["B1"]}}), at({state: "merged"}, {settled: {sprints: ["B1"]}})]));
""", encoding="utf-8")
    out = subprocess.run(["node", str(f)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert out.returncode == 0, out.stderr
    a, b, c, d = json.loads(out.stdout)
    assert a.startswith("Left over Its sprints are done, but 1 commit") and b == ""
    assert c == "Finished Its sprints were done elsewhere" and "B1 was put right on main" in d
