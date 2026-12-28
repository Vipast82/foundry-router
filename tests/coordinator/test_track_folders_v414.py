"""v0.181.414, tracks/folders.py: the folders of finished sprints that stayed. Throwaway repositories, real git."""
import json
import os
import subprocess
import sys
import time

import pytest

from foundry_automation import schema
from foundry_coordinator import automation
from foundry_coordinator import states as S
from foundry_coordinator.tracks import folders as F
from foundry_coordinator.tracks.manager import TrackError
from tests.client.test_disk_report_v411 import link
from tests.coordinator.helpers import git
from tests.coordinator.test_tracks_manager import env


class Lab:
    def __init__(self, tmp_path):
        self.c, self.P, self.root = env(tmp_path)
        self.tmp = tmp_path
        self.now = time.time()
        self.c.clock = lambda: self.now
        self.on(False)

    def on(self, yes=True):
        automation.set_live(self.P, "clean_sprint_folders", yes)

    def sprint(self, name, task, merged=True, state="stopped", done=True):
        """A track whose sprint is complete, its commit on main, and whose folder stayed."""
        row = self.c.tracks.create(self.P, name, [task], actor="t")
        wt = row["worktree"]
        os.makedirs(os.path.join(wt, "docs", "evidence", task), exist_ok=True)
        with open(os.path.join(wt, "docs", "evidence", task, "a.txt"), "w") as f:
            f.write("seen")
        git(wt, "add", "-A")
        git(wt, "commit", "-q", "-m", f"{task}: work")
        head = git(wt, "rev-parse", "HEAD")
        if merged:
            git(self.root, "merge", "-q", "--no-edit", "track/" + name)
        self.c.approve("game", task, [], "t")
        with self.c.store.tx():
            self.c.store.x("UPDATE tasks SET state=?, head_sha=? WHERE project_id='game' AND task_id=?",
                           (S.COMPLETE if done else S.FAILED, head, task))
        self.c.store.update_track("game", name, state=state)
        return wt

    def job(self, may=lambda name: True, one=None):
        return F.job_for(self.c, self.P, may, one)

    def look(self):
        box = {}
        F.run(self.job(), box)
        assert not box.get("error"), box
        return {r["name"]: r for r in box["rows"]}

    def step(self, seconds=0):
        """A few passes of the coordinator, its worker run at once: a look, and what follows from it."""
        self.now += seconds
        for _ in range(4):
            F.tick(self.c, self.P, start=lambda fn, args: fn(*args))

    def events(self, kind):
        return [e["detail"] for e in self.c.store.events("game", 200) if e["kind"] == kind]


@pytest.fixture
def lab(tmp_path):
    return Lab(tmp_path)


def old(path, seconds=7200):
    os.utime(path, (time.time() - seconds, time.time() - seconds))


def test_the_switch_is_off_as_delivered_and_has_a_control():
    assert schema.AUTOMATION_DEFAULTS["clean_sprint_folders"] is False
    f = schema.find_field("automation.clean_sprint_folders")
    assert f.type == "bool" and "The branch stays" in f.description


def test_off_it_lists_and_removes_nothing(lab):
    wt = lab.sprint("go1", "B1")
    lab.step()
    lab.step(F.SETTLE_S + 1)
    v = F.view(lab.c.store, lab.P)
    assert v["on"] is False and [(r["name"], r["go"], r["how"]) for r in v["rows"]] == [("go1", True, "checkout")]
    assert v["rows"][0]["bytes"] > 0 and "holds all of it" in v["rows"][0]["why"]
    for _ in range(4):
        lab.step(F.DAY + 1)
    assert os.path.isdir(wt) and lab.events("track_folder_removed") == []


def test_on_one_goes_per_pass_and_the_branch_and_the_evidence_stay(lab):
    a, b = lab.sprint("go1", "B1"), lab.sprint("go2", "A1")
    tip = git(a, "rev-parse", "HEAD")
    lab.on()
    lab.step()
    lab.step(F.SETTLE_S + 1)
    assert [os.path.isdir(a), os.path.isdir(b)].count(True) == 1
    lab.step(F.AGAIN_S + 1)
    assert not os.path.exists(a) and not os.path.exists(b)
    assert sorted(d["folder"] for d in lab.events("track_folder_removed")) == ["go1", "go2"]
    assert git(lab.root, "rev-parse", "track/go1") == tip
    assert git(lab.root, "show", "main:docs/evidence/B1/a.txt") == "seen"
    assert "go1" not in git(lab.root, "worktree", "list")
    assert F.view(lab.c.store, lab.P)["cleaned"]["n"] == 1
    lab.step(F.DAY + 1)
    assert F.view(lab.c.store, lab.P)["rows"] == []


def spoil(name):
    def deco(fn):
        CASES.append(pytest.param(fn, id=name))
        return fn
    return deco


CASES: list = []


@spoil("a changed file")
def _(lab, wt):
    with open(os.path.join(wt, "docs", "evidence", "B1", "a.txt"), "w") as f:
        f.write("changed")
    return "changed file"


@spoil("a staged file")
def _(lab, wt):
    with open(os.path.join(wt, "n.txt"), "w") as f:
        f.write("n")
    git(wt, "add", "n.txt")
    return "changed file"


@spoil("an untracked file")
def _(lab, wt):
    os.makedirs(os.path.join(wt, "docs", "evidence", "B9"))
    with open(os.path.join(wt, "docs", "evidence", "B9", "only-here.png"), "w") as f:
        f.write("x")
    return "only-here.png"


@spoil("an untracked file where git is told not to say so")
def _(lab, wt):
    git(lab.root, "config", "status.showUntrackedFiles", "no")
    with open(os.path.join(wt, "u.txt"), "w") as f:
        f.write("x")
    return "u.txt"


@spoil("an ignored file that is not Foundry's")
def _(lab, wt):
    with open(os.path.join(lab.root, ".git", "info", "exclude"), "a") as f:
        f.write("*.key\nbuild/\n")
    with open(os.path.join(wt, "mine.key"), "w") as f:
        f.write("x")
    return "mine.key"


@spoil("a file git is told not to look at")
def _(lab, wt):
    git(wt, "update-index", "--assume-unchanged", "docs/evidence/B1/a.txt")
    with open(os.path.join(wt, "docs", "evidence", "B1", "a.txt"), "w") as f:
        f.write("changed, and git says nothing")
    return "told not to look"


@spoil("a commit that main does not hold")
def _(lab, wt):
    git(wt, "commit", "-q", "--allow-empty", "-m", "late")
    return "does not hold its last commit"


@spoil("not on its branch")
def _(lab, wt):
    git(wt, "checkout", "-q", "--detach")
    return "not on its track's branch"


@spoil("a merge under way")
def _(lab, wt):
    gd = git(wt, "rev-parse", "--absolute-git-dir")
    with open(os.path.join(gd, "MERGE_HEAD"), "w") as f:
        f.write(git(wt, "rev-parse", "HEAD") + "\n")
    return "in the middle"


@spoil("git is writing")
def _(lab, wt):
    open(os.path.join(git(wt, "rev-parse", "--absolute-git-dir"), "index.lock"), "w").close()
    return "in the middle"


@spoil("locked")
def _(lab, wt):
    git(lab.root, "worktree", "lock", wt)
    return "locked"


@spoil("a link that leads outside")
def _(lab, wt):
    far = lab.tmp / "far"
    far.mkdir()
    (far / "keep.txt").write_text("keep")
    os.makedirs(os.path.join(wt, "tmp"))
    link(os.path.join(wt, "tmp", "out"), far)
    with open(os.path.join(lab.root, ".git", "info", "exclude"), "a") as f:
        f.write("tmp/\n")
    return "leads outside"


@spoil("its track is live")
def _(lab, wt):
    lab.c.store.update_track("game", "go1", state="running")
    return "its track is running"


@spoil("its sprint is not complete")
def _(lab, wt):
    lab.c.store.x("UPDATE tasks SET state=? WHERE task_id='B1'", (S.FAILED,))
    return "is not complete"


@spoil("its merge failed and can be asked for again")
def _(lab, wt):
    lab.c.store.update_track("game", "go1", state="failed")
    return "can still be asked for again"


@spoil("a repository in its scratch folder")
def _(lab, wt):
    with open(os.path.join(lab.root, ".git", "info", "exclude"), "a") as f:
        f.write("tmp/\n")
    git(wt, "clone", "-q", lab.root, os.path.join(wt, "tmp", "deep", "clone"))
    return "made a repository in it"


@spoil("a bare repository in its scratch folder")
def _(lab, wt):
    with open(os.path.join(lab.root, ".git", "info", "exclude"), "a") as f:
        f.write(".plan/tmp/\n")
    git(wt, "init", "-q", "--bare", os.path.join(wt, ".plan", "tmp", "b"))
    return "made a repository in it"


@spoil("its sprint ran on a slot")
def _(lab, wt):
    lab.c.store.merge_track_data("game", "go1", host="slot-1")
    return "ran on a slot"


@spoil("its merge is being tested")
def _(lab, wt):
    lab.c.store.merge_track_data("game", "go1", candidate={"head": "x"})
    return "still being tested"


@spoil("no track made it")
def _(lab, wt):
    lab.c.store.delete_track("game", "go1")
    return "no track of this project"


@spoil("git does not know it")
def _(lab, wt):
    os.remove(os.path.join(wt, ".git"))
    git(lab.root, "worktree", "prune")
    return "git does not know it"


@pytest.mark.parametrize("case", CASES)
def test_what_makes_a_folder_stay(lab, case):
    wt = lab.sprint("go1", "B1")
    assert lab.look()["go1"]["go"] is True
    why = case(lab, wt)
    row = lab.look()["go1"]
    assert row["go"] is False and why in row["why"], row
    before = sorted(os.listdir(wt))
    lab.on()
    lab.step()
    lab.step(F.SETTLE_S + 1)
    lab.step(F.DAY + 1)
    assert sorted(os.listdir(wt)) == before and lab.events("track_folder_removed") == []
    if (lab.tmp / "far").exists():
        assert (lab.tmp / "far" / "keep.txt").read_text() == "keep"


def test_work_that_never_reached_main(lab):
    lab.sprint("go1", "B1", merged=False)
    assert "main does not hold its last commit" in lab.look()["go1"]["why"]


def test_a_program_that_works_in_it(lab):
    wt = lab.sprint("go1", "B1")
    p = subprocess.Popen([sys.executable, "-c", "print('in', flush=True); input()"], cwd=os.path.join(wt, "docs"),
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        p.stdout.readline()
        row = lab.look()["go1"]
        assert row["go"] is False and "uses it" in row["why"]
        with open(os.path.join(wt, "docs", "evidence", "B1", "a.txt")):
            assert F.in_use(wt)
    finally:
        p.communicate(b"\n", timeout=20)
    assert lab.look()["go1"]["go"] is True


def test_what_foundry_writes_itself_does_not_hold_it(lab):
    wt = lab.sprint("go1", "B1")
    with open(os.path.join(lab.root, ".git", "info", "exclude"), "a") as f:
        f.write("__pycache__/\ntmp/\n.plan/tmp/\nkilo.jsonc.bak-*\n")
    for p in ("tools/__pycache__/x.pyc", "tmp/scratch.txt", ".plan/tmp/gate/r.json", "kilo.jsonc.bak-20270301-101112"):
        os.makedirs(os.path.dirname(os.path.join(wt, p)), exist_ok=True)
        with open(os.path.join(wt, p), "w") as f:
            f.write("x")
    row = lab.look()["go1"]
    assert row["go"] is True and row["why"].endswith(
        "except Foundry's own .plan/tmp/, __pycache__, kilo.jsonc copies, tmp/") , row
    lab.on()
    lab.step()
    lab.step(F.SETTLE_S + 1)
    assert not os.path.exists(wt)


@pytest.mark.parametrize("path,ours", [
    ("tools/guard/__pycache__/", True), ("__pycache__/a.pyc", True), ("tmp/", True), (".plan/tmp/x", True), ("kilo.jsonc", True),
    ("kilo.jsonc.bak-20270301-101112", True), (".kilo/.gitignore", True), ("opencode.json", True),
    ("src/tmp/", False), ("tmp2/", False), ("kilo.jsonc.bak-mine", False), ("src/kilo.jsonc", False), (".plan/", False),
    (".plan/notes.md", False), ("my__pycache__/", False), ("docs/evidence/x.png", False), (".env", False), (".kilo/", False)])
def test_the_list_of_what_is_foundrys_own(path, ours):
    assert bool(F.OURS.fullmatch(path)) is ours


def test_empty_folders_git_does_not_know(lab):
    lab.sprint("go1", "B1")
    root = os.path.join(lab.root, ".tracks")
    for n in ("left", "fresh", "full"):
        os.makedirs(os.path.join(root, n, *(["inner"] if n == "full" else [])))
    old(os.path.join(root, "left"))
    old(os.path.join(root, "full"))
    got = lab.look()
    assert (got["left"]["go"], got["left"]["how"]) == (True, "empty")
    assert "new" in got["fresh"]["why"] and "git does not know it" in got["full"]["why"]
    lab.on()
    lab.step()
    lab.step(F.SETTLE_S + 1)                       # the checkout first
    lab.step(F.AGAIN_S + 1)
    assert sorted(os.listdir(root)) == ["fresh", "full"]
    assert [d["folder"] for d in reversed(lab.events("track_folder_removed"))] in (["go1", "left"], ["left", "go1"])


def test_a_link_among_the_folders_is_left_alone(lab):
    lab.sprint("go1", "B1")
    far = lab.tmp / "far"
    (far / "x").mkdir(parents=True)
    link(os.path.join(lab.root, ".tracks", "linked"), far)
    assert lab.look()["linked"]["why"] == "it is a link"


def test_not_while_a_merge_runs(lab):
    wt = lab.sprint("go1", "B1")
    lab.sprint("go2", "A1", state="merging")
    lab.on()
    lab.step()
    lab.step(F.SETTLE_S + 1)
    lab.step(F.DAY + 1)
    assert os.path.isdir(wt)
    lab.c.store.update_track("game", "go2", state="merged")
    lab.step(60)
    assert not os.path.exists(wt)


def test_a_merge_that_begins_or_a_switch_that_goes_off_during_the_look(lab):
    wt = lab.sprint("go1", "B1")
    lab.on()
    lab.step()
    held = []
    lab.now += F.SETTLE_S + 1
    F.tick(lab.c, lab.P, start=lambda fn, args: held.append((fn, args)))
    lab.on(False)
    F.tick(lab.c, lab.P)                           # the coordinator goes on meanwhile
    fn, args = held[0]
    fn(*args)
    F.tick(lab.c, lab.P)
    assert os.path.isdir(wt) and lab.events("track_folder_removed") == []


def test_a_track_that_runs_again_after_the_look(lab, monkeypatch):
    wt = lab.sprint("go1", "B1")
    real, n = F.judge, []
    lab.on()

    def judge(job, name, trees):
        got = real(job, name, trees)
        n.append(name)
        if len(n) == 2:                            # the second look, right before it would go
            lab.c.store.update_track("game", "go1", state="running")
            F.tick(lab.c, lab.P)                   # the coordinator's next pass sees it
        return got
    monkeypatch.setattr(F, "judge", judge)
    lab.step()
    lab.step(F.SETTLE_S + 1)
    assert n == ["go1", "go1"] and os.path.isdir(wt)
    assert "runs again" in lab.events("track_folder_not_removed")[0]["why"]


def test_what_changes_between_the_look_and_the_removal(lab, monkeypatch):
    wt = lab.sprint("go1", "B1")
    real = F.remove

    def late(job, row):
        with open(os.path.join(wt, "late.txt"), "w") as f:
            f.write("x")
        return real(job, row)
    monkeypatch.setattr(F, "remove", late)
    lab.on()
    lab.step()
    lab.step(F.SETTLE_S + 1)
    assert os.path.exists(os.path.join(wt, "late.txt"))
    assert "late.txt" in lab.events("track_folder_not_removed")[0]["why"]
    v = F.view(lab.c.store, lab.P)
    assert v["rows"][0]["go"] is False and "was not removed" in v["rows"][0]["why"]


def test_an_ignored_file_that_comes_during_the_last_look(lab, monkeypatch):
    wt = lab.sprint("go1", "B1")
    with open(os.path.join(lab.root, ".git", "info", "exclude"), "a") as f:
        f.write(".env\n")
    real, n = F.in_use, []

    def in_use(path):
        n.append(path)
        if len(n) == 2:
            with open(os.path.join(wt, ".env"), "w") as f:
                f.write("mine")
        return real(path)
    monkeypatch.setattr(F, "in_use", in_use)
    lab.on()
    lab.step()
    lab.step(F.SETTLE_S + 1)
    assert os.path.exists(os.path.join(wt, ".env")) and ".env" in lab.events("track_folder_not_removed")[0]["why"]


def test_a_failed_track_whose_work_the_owner_marked_as_delivered(lab):
    lab.sprint("go1", "B1", state="failed")
    lab.c.store.merge_track_data("game", "go1", delivered={"by": "t"})
    assert lab.look()["go1"]["go"] is True


def test_git_that_stops_half_way(lab, monkeypatch):
    wt = lab.sprint("go1", "B1")
    real = F._git

    def half(cwd, *a, **k):
        if a[:2] != ("worktree", "remove"):
            return real(cwd, *a, **k)
        real(cwd, *a, **k)                          # what git does when one file is held: the rest is gone,
        os.makedirs(os.path.join(wt, "docs"))       # it no longer knows the checkout, and it fails
        raise subprocess.TimeoutExpired("git", 1)
    monkeypatch.setattr(F, "_git", half)
    lab.on()
    lab.step()
    lab.step(F.SETTLE_S + 1)
    assert "Delete the rest by hand" in lab.events("track_folder_partly_removed")[0]["text"]
    assert lab.events("track_folder_removed") == [] == lab.events("track_folder_not_removed")
    lab.step(F.DAY + 1)
    v = F.view(lab.c.store, lab.P)
    assert v["rows"][0]["go"] is False and "by hand" in v["rows"][0]["why"] and os.path.isdir(wt)


@pytest.mark.parametrize("left", [True, False])
def test_a_restart_during_a_removal_loses_no_event(lab, left):
    wt = lab.sprint("go1", "B1")
    lab.on()
    lab.step()
    lab.now += F.SETTLE_S + 1
    F.tick(lab.c, lab.P, start=lambda fn, args: fn(*args))
    F.tick(lab.c, lab.P, start=lambda fn, args: None)        # written down, and started: then the end
    assert F.record(lab.c.store, "game")["removing"]["name"] == "go1"
    if not left:
        git(lab.root, "worktree", "remove", wt)
    lab.c.__dict__.pop("_track_folders")
    lab.on(False)
    lab.step()
    assert lab.events("track_folder_removed") == []
    lab.step(F.SETTLE_S + 1)
    assert len(lab.events("track_folder_removed")) == (0 if left else 1)
    assert len(lab.events("track_folder_not_removed")) == (1 if left else 0)
    assert "removing" not in F.record(lab.c.store, "game")


def test_a_removal_that_could_not_be_started(lab):
    lab.sprint("go1", "B1")
    lab.on()
    lab.step()
    lab.now += F.SETTLE_S + 1
    F.tick(lab.c, lab.P, start=lambda fn, args: fn(*args))

    def no(fn, args):
        raise RuntimeError("can't start new thread")
    F.tick(lab.c, lab.P, start=no)
    assert F.removing(lab.c, "game") == ""
    lab.step(F.DAY + 1)
    assert "could not begin" in lab.events("track_folder_not_removed")[0]["why"]
    assert len(lab.events("track_folder_removed")) == 1            # and the look after it does it


def test_no_new_merge_of_a_track_whose_folder_goes_or_went(lab):
    lab.sprint("go1", "B1")
    lab.on()
    lab.step()
    lab.now += F.SETTLE_S + 1
    F.tick(lab.c, lab.P, start=lambda fn, args: fn(*args))
    held = []
    F.tick(lab.c, lab.P, start=lambda fn, args: held.append((fn, args)))
    with pytest.raises(TrackError, match="being removed now"):
        lab.c.tracks.merger.request(lab.P, "go1", "t")
    held[0][0](*held[0][1])
    lab.step()
    with pytest.raises(TrackError, match="is gone, so there is nothing to merge"):
        lab.c.tracks.merger.request(lab.P, "go1", "t")
    assert lab.c.store.track("game", "go1")["state"] == "stopped"


def test_a_tracks_folder_that_is_a_link(lab):
    lab.sprint("go1", "B1")
    root = os.path.join(lab.root, ".tracks")
    os.replace(root, str(lab.tmp / "moved"))
    link(root, lab.tmp / "moved")
    lab.on()
    lab.step()
    lab.step(F.SETTLE_S + 1)
    v = F.view(lab.c.store, lab.P)
    assert "is a link to another place" in v["error"] and v["rows"] == [] and (lab.tmp / "moved" / "go1").is_dir()


def test_git_itself_is_asked_without_force(lab, monkeypatch):
    lab.sprint("go1", "B1")
    seen = []
    real = F._git
    monkeypatch.setattr(F, "_git", lambda cwd, *a, **k: (seen.append(a), real(cwd, *a, **k))[1])
    lab.on()
    lab.step()
    lab.step(F.SETTLE_S + 1)
    rm = [a for a in seen if a[:2] == ("worktree", "remove")]
    assert len(rm) == 1 and not any(x in ("--force", "-f") for x in rm[0])
    assert not any(a[:2] == ("worktree", "prune") or a[0] in ("branch", "update-ref", "clean") for a in seen)


def test_a_game_without_tracks_and_a_broken_repository(lab):
    lab.step()
    lab.step(F.SETTLE_S + 1)
    assert F.view(lab.c.store, lab.P)["rows"] == []
    box = {}
    F.run({**lab.job(), "root": str(lab.tmp), "workspace": str(lab.tmp / "nowhere")}, box)
    assert box["done"] and box["error"]


def test_the_status_carries_the_list(lab):
    from foundry_coordinator.control import ControlChannel
    lab.sprint("go1", "B1")
    lab.step()
    lab.step(F.SETTLE_S + 1)
    ch = ControlChannel.__new__(ControlChannel)
    ch.c, ch.store, ch.clock = lab.c, lab.c.store, lab.c.clock
    st = ch._track_status_of(lab.c.tracks, lab.P)
    assert st["cleanup"][0]["what"] == "sprint_folders" and st["cleanup"][0]["rows"][0]["name"] == "go1"
    json.dumps(st["cleanup"])
