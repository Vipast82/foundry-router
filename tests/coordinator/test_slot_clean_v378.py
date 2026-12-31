"""The automatic slot clean-up (slot_clean.py, slot_trim.py): v0.181.378. Every test runs the real
scripts and the real git on a make-believe slot (slot_lab.py) made of throwaway repositories."""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import tarfile
import threading
import time
from pathlib import Path

import pytest

from foundry_coordinator import automation, slot_clean as SC, slot_trim as T, slotkeep
from foundry_coordinator import slots as SL
from tests.coordinator.slot_lab import DAY, NOW, Lab, bash, git

ON = SC._on                                            # before conftest.py turns it off
pytestmark = pytest.mark.skipif(not bash(), reason="no bash")


@pytest.fixture()
def lab(tmp_path, monkeypatch):
    monkeypatch.setenv("FOUNDRY_BLENDER_DIR", str(tmp_path / "blender"))
    for k in ("LAB_FAIL", "LAB_BUSY", "LAB_SERVES"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(SC, "AGAIN_S", 0.1)
    monkeypatch.setattr(SC, "SILENT_S", 1)
    return Lab(tmp_path)


def job(lab, tmp_path, **more) -> dict:
    return {"project": "game", "workspace": str(lab.ws), "branch": "main", "state_dir": str(tmp_path / "state"),
            "owner": "ws-game", "now": NOW, "stamp": "20261222-120000", "days": 21, "open": [], "finished": [],
            "blender": ["ws"], "store": "", "limits": {"worth": 1000, "spare": 0, "grace": 0},
            "evidence": True,           # v0.181.389: these are the tests of a project that leaves it out
            **more}


def clean(lab, tmp_path, ok=True, **more) -> dict:
    box: dict = {}
    SC.run(lab.slot, job(lab, tmp_path, **more), box)
    assert box["ok"] is ok, json.dumps(box)
    assert "done" in box
    return box


def whole(lab, *checkouts):
    lab.fsck()
    for co in checkouts:
        lab.fsck(co)


def saves(tmp_path) -> Path:
    return tmp_path / "state" / "slot-saves" / "slot-1"


def test_a_clean_up_keeps_the_window_and_frees_the_rest(lab, tmp_path):
    lab.branch("done", lab.at(40), NOW - 40 * DAY)
    git(lab.ws, "push", "-q", str(lab.bare), "done:refs/heads/slot/DONE-1", "done:refs/heads/blender/DONE-1",
        "done:refs/heads/slot/OPEN-1", "done:refs/heads/blender/ws", "done:refs/heads/slot/WHO-KNOWS")
    co, bl = lab.checkout(), lab.checkout("blender")
    ws_before, before = git(lab.ws, "for-each-ref") + git(lab.ws, "count-objects", "-v"), lab.size()
    box = clean(lab, tmp_path, finished=["DONE-1"], open=[{"id": "OPEN-1", "start": 0, "base": ""}])
    assert box["cut_done"] and box["branches"] == 2
    whole(lab, co, bl)
    assert lab.size() < before * 0.6
    refs = lab.refs()
    assert "refs/heads/slot/DONE-1" not in refs and "refs/heads/blender/DONE-1" not in refs
    assert {"refs/heads/slot/_keep", "refs/heads/slot/OPEN-1", "refs/heads/blender/ws", "refs/heads/slot/WHO-KNOWS"} <= set(refs)
    # every commit from the cut on is there with its parents, the ones before are gone
    got = set(git(lab.bare, "rev-list", "main").split())
    assert lab.at(21) in got and lab.at(22) in got and lab.at(24) not in got
    assert git(lab.bare, "cat-file", "-e", lab.at(30), rc=None) == "" and T.have(str(lab.bare), [lab.at(30)]) == set()
    assert git(co, "merge-base", "HEAD", lab.at(15)) == lab.at(15)
    # the checkouts borrow all of it and lost the old evidence, not the source
    assert not list((co / ".git" / "objects" / "pack").glob("*.pack"))
    assert not (co / "docs" / "evidence").exists() and (co / "src" / "a.lua").exists() and git(co, "status", "--porcelain") == ""
    # this machine's copy is as it was
    assert git(lab.ws, "for-each-ref") + git(lab.ws, "count-objects", "-v") == ws_before


def test_a_second_clean_up_finds_nothing_to_do_and_a_later_cut_moves_on(lab, tmp_path):
    co = lab.checkout()
    clean(lab, tmp_path)
    size = lab.size()
    box = clean(lab, tmp_path, limits={"spare": 0, "grace": 0})
    assert not box.get("cut_done") and box["cut_skipped"] == "" and lab.size() <= size + 5000
    box = clean(lab, tmp_path, days=5)
    assert box["cut_done"] and lab.size() < size * 0.5
    whole(lab, co)
    assert T.have(str(lab.bare), [lab.at(10)]) == set() and T.have(str(lab.bare), [lab.at(4)])


def test_changed_untracked_and_staged_files_are_saved_and_stay(lab, tmp_path):
    co = lab.checkout()
    (co / "src" / "a.lua").write_bytes(b"mine\n")
    (co / "new é.txt").write_bytes(b"new")
    (co / "docs" / "evidence" / "S30" / "a.png").write_bytes(b"changed")
    old = git(co, "show", f"{lab.at(50)}:src/a.lua")
    (co / "src" / "old.lua").write_bytes(old.encode() + b"\n")        # its content exists in an old commit only
    git(co, "add", "src/old.lua")
    before = T.status(str(co))
    box = clean(lab, tmp_path)
    assert box["files"] == 4 and T.status(str(co)) == before
    whole(lab, co)
    assert git(co, "show", ":src/old.lua") == old
    tar = next(saves(tmp_path).glob("*/*game.tar"))
    with tarfile.open(tar) as tf:
        names = {m.name: tf.extractfile(m).read() for m in tf if m.name != "manifest.json"}
    assert names["files/src/a.lua"] == b"mine\n" and names["files/new é.txt"] == b"new" and len(names) == 4
    # the next one sends only what changed since
    (co / "src" / "a.lua").write_bytes(b"mine 2\n")
    assert clean(lab, tmp_path, stamp="20261223-120000")["files"] == 1


def test_commits_only_the_slot_has_are_in_the_backup_file_and_kept(lab, tmp_path):
    co = lab.checkout()
    lone = lab.commit("made on the slot", {"src/slot.lua": "x"}, NOW - 2 * DAY, cwd=co)
    git(co, "reset", "-q", "--hard", "HEAD~1")
    kept = lab.commit("on it now", {"src/slot2.lua": "x"}, NOW - 1 * DAY, cwd=co)
    box = clean(lab, tmp_path)
    assert box["commits"] == 2
    bundle = saves(tmp_path) / "20261222-120000" / "commits.bundle"
    back = tmp_path / "back"
    git(tmp_path, "clone", "-q", "--bare", str(lab.ws), str(back))
    git(back, "fetch", "-q", str(bundle), "refs/saved/*:refs/saved/*")
    assert T.have(str(back), [lone, kept]) == {lone, kept}
    assert git(co, "rev-parse", "HEAD") == kept and T.have(str(lab.bare), [kept]) == {kept}
    assert T.have(str(lab.ws), [lone, kept]) == set()                    # never written into the project's repository
    whole(lab, co)
    assert clean(lab, tmp_path, stamp="20261223-120000")["commits"] == 0


def test_the_cut_never_passes_the_start_of_an_open_sprint(lab, tmp_path):
    base = lab.at(45)
    co = lab.checkout()
    box = clean(lab, tmp_path, open=[{"id": "LONG-1", "start": NOW - 44 * DAY, "base": base}])
    assert box["held_back"] == "LONG-1" and T.have(str(lab.bare), [base]) == {base}
    assert T.have(str(lab.bare), [lab.at(50)]) == set()
    assert (co / "docs").exists() is False or not (co / "docs" / "evidence" / "S30").exists()
    whole(lab, co)


@pytest.mark.parametrize("base,when", [(0, 0), (10, 9), (40, 39), (55, 1)])
def test_a_branch_is_pushed_whenever_it_started(lab, tmp_path, base, when, monkeypatch):
    """On the newest commit, inside the window, from before the cut, and an old one with new work."""
    monkeypatch.setenv(SL.EVIDENCE_ENV, "out")        # the project leaves old evidence out
    co = lab.checkout()
    clean(lab, tmp_path)
    c = lab.branch("late", lab.at(base), NOW - when * DAY + 60)
    ok, why = SL.push_sources(lab.slot, str(lab.ws), "LATE-1", c)
    assert ok, why
    lab.fsck()
    assert lab.refs()["refs/heads/slot/LATE-1"] == c
    assert SL.history_ready(lab.slot, lab._p(co), "LATE-1") == ""
    git(co, "fetch", "-q", "origin", "+refs/heads/*:refs/remotes/origin/*")
    git(co, "checkout", "-q", "--force", "--detach", "origin/slot/LATE-1")
    lab.fsck(co)
    assert git(co, "diff", "--name-only", lab.at(base), "HEAD") == "src/late.lua"
    # its next commit goes the plain way, and one that merges the main branch in
    git(lab.ws, "checkout", "-q", "late")
    c2 = lab.commit("more", {"src/late.lua": "-- 2\n"}, NOW + 60)
    git(lab.ws, "merge", "-q", "-X", "theirs", "--no-edit", "main", when=NOW + 120, rc=0)
    c3 = git(lab.ws, "rev-parse", "HEAD")
    for c in (c2, c3):
        ok, why = SL.push_sources(lab.slot, str(lab.ws), "LATE-1", c)
        assert ok, why
        lab.fsck()
    # and the next clean-up takes it as it is
    git(lab.ws, "checkout", "-q", "main")
    clean(lab, tmp_path, open=[{"id": "LATE-1", "start": NOW, "base": ""}], stamp="20261223-120000")
    whole(lab, co)
    assert lab.refs()["refs/heads/slot/LATE-1"] == c3


def test_an_old_commit_itself_and_a_merge_across_the_cut_are_pushed(lab, tmp_path):
    lab.checkout()
    side = lab.branch("side", lab.at(50), NOW - 45 * DAY)
    clean(lab, tmp_path)
    for name, c in (("OLD-1", lab.at(33)), ("OLD-2", side)):
        assert SL.push_sources(lab.slot, str(lab.ws), name, c)[0]
        lab.fsck()
    git(lab.ws, "checkout", "-q", "-b", "m", lab.at(5))
    git(lab.ws, "merge", "-q", "--no-edit", "side", when=NOW)
    ok, why = SL.push_sources(lab.slot, str(lab.ws), "MERGE-1", git(lab.ws, "rev-parse", "HEAD"))
    assert ok, why
    lab.fsck()


def test_a_missing_checkout_is_made_and_borrows(lab, tmp_path):
    clean(lab, tmp_path)
    assert SL.history_ready(lab.slot, lab._p(lab.co), "") == ""
    git(lab.co, "fetch", "-q", "origin", "+refs/heads/*:refs/remotes/origin/*")
    git(lab.co, "checkout", "-q", "--detach", "origin/main")
    lab.fsck(lab.co)
    assert T.size_of(str(lab.co / ".git" / "objects")) < 5000


def test_a_sprints_own_evidence_comes_back_before_its_gate(lab, tmp_path, monkeypatch):
    monkeypatch.setenv(SL.EVIDENCE_ENV, "out")        # the project leaves old evidence out
    co = lab.checkout()
    clean(lab, tmp_path)
    c = lab.branch("ev", "main", NOW, {"docs/evidence/EV-1/a.png": b"x", "docs/evidence/EV-10/a.png": b"x"})
    assert SL.push_sources(lab.slot, str(lab.ws), "EV-1", c)[0]
    assert SL.history_ready(lab.slot, lab._p(co), "EV-1") == ""
    git(co, "fetch", "-q", "origin", "+refs/heads/*:refs/remotes/origin/*")
    git(co, "checkout", "-q", "--force", "--detach", c)
    assert sorted(p.name for p in (co / "docs" / "evidence").iterdir()) == ["EV-1"]


def test_scratch_folders_are_emptied_except_what_is_still_needed(lab, tmp_path):
    co = lab.checkout()
    for rel, age in ((".plan/tmp/gate/OLD-1/abc.sprint.json", 40), (".plan/tmp/gate/OLD-1/run.log", 1),
                     (".plan/tmp/gate/NEW-1/abc.sprint.json", 2), (".plan/tmp/gate/OPEN-1/run.log", 40),
                     (".plan/tmp/review/OPEN-10/x.html", 1), ("tmp/big.bin", 1), ("tmp/open-1_notes.txt", 1)):
        p = co / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x")
        os.utime(p, (NOW - age * DAY, NOW - age * DAY))
    box = clean(lab, tmp_path, open=[{"id": "OPEN-1", "start": NOW, "base": ""}])
    left = sorted(lab._p(p.relative_to(co)) for top in (".plan/tmp", "tmp") for p in (co / top).rglob("*") if p.is_file())
    assert left == [".plan/tmp/gate/NEW-1/abc.sprint.json", ".plan/tmp/gate/OPEN-1/run.log", "tmp/open-1_notes.txt"]
    assert box["scratch"] == 4


STEPS = ["host.look", "box.look", "box.files", "box.files:half", "box.walk", "box.pack:half", "host.drop", "box.sparse",
         "box.scratch", "host.pack", "box.cut", "host.swap", "host.check", "box.check"]


@pytest.mark.parametrize("step", STEPS)
def test_a_step_that_breaks_off_leaves_the_slot_usable(lab, tmp_path, monkeypatch, step):
    git(lab.ws, "push", "-q", str(lab.bare), "main:refs/heads/slot/DONE-1")
    co = lab.checkout()
    (co / "src" / "a.lua").write_bytes(b"mine\n")
    lone = lab.commit("made on the slot", {"src/slot.lua": "x"}, NOW - 2 * DAY, cwd=co)
    (co / "src" / "a.lua").write_bytes(b"mine again\n")
    monkeypatch.setenv("LAB_FAIL", step)
    box = clean(lab, tmp_path, ok=False, finished=["DONE-1"])
    assert box["why"] and not box.get("busy"), box
    done = lab.ops()
    if step in STEPS[:6]:                       # nothing was removed before all was saved and proved
        assert not {"host.drop", "box.sparse", "box.scratch", "host.pack", "box.cut", "host.swap"} & set(done)
        assert "refs/heads/slot/DONE-1" in lab.refs()
    monkeypatch.delenv("LAB_FAIL")
    whole(lab, co)
    assert git(co, "rev-parse", "HEAD") == lone and (co / "src" / "a.lua").read_text() == "mine again\n"
    ok, why = SL.push_sources(lab.slot, str(lab.ws), "NEXT-1", lab.branch("next", lab.at(30), NOW))
    assert ok, why
    lab.fsck()
    # and the next one goes through
    clean(lab, tmp_path, finished=["DONE-1"], stamp="20261223-120000", open=[{"id": "NEXT-1", "start": NOW, "base": ""}])
    whole(lab, co)


class Down(BaseException):
    """The slot's machine goes down here."""


def goes_down(monkeypatch, n: int) -> dict:
    """slot_trim.py stops at its n-th change of a file, a git command counted as one."""
    seen = {"n": 0}

    def at(real):
        def f(*a, **k):
            seen["n"] += 1
            if seen["n"] == n:
                raise Down()
            return real(*a, **k)
        return f
    git_, remove, replace = T.git, T.remove, os.replace
    monkeypatch.setattr(T, "git", at(git_))
    monkeypatch.setattr(T, "remove", at(remove))
    monkeypatch.setattr(T.os, "replace", at(replace))
    return seen


def test_a_machine_that_goes_down_anywhere_in_the_cut_leaves_whole_copies(lab, tmp_path, monkeypatch):
    """The cut of the checkouts and the swap, stopped at every single step of them."""
    co = lab.checkout()
    kept = lab.commit("on it now", {"src/slot2.lua": "x"}, NOW - 40 * DAY, cwd=co)
    (co / "src" / "a.lua").write_bytes(b"mine\n")
    monkeypatch.setenv("HOME", str(lab.home))
    monkeypatch.setenv("USERPROFILE", str(lab.home))
    git(lab.ws, "push", "-q", str(lab.bare), "main:refs/heads/slot/_keep")
    git(co, "push", "-q", str(lab.bare), f"{kept}:refs/foundry/keep/game/0")
    everything = {"repo": lab._p(co), "store": ""}
    ask = {"bare": str(lab.bare), "cut": NOW - 21 * DAY, "holds": {"refs/foundry/keep/game/0": kept}, "worth": 1000, "spare": 0}
    clean_copy = tmp_path / "copy"
    import shutil
    shutil.copytree(lab.dir, clean_copy)
    done, n = set(), 0
    while done != {"box", "host"}:
        n += 1
        for side in ("box", "host"):
            if side in done:
                continue
            for d in ("root", "home"):
                shutil.rmtree(lab.dir / d, onerror=SC._force)
                shutil.copytree(clean_copy / d, lab.dir / d)
            plan = T.host_pack(ask)
            assert plan["ready"]
            if side == "host":
                T.box_cut({"all": everything, "shallow": plan["shallow"]})
            with monkeypatch.context() as m:
                goes_down(m, n)
                try:
                    if side == "box":
                        T.box_cut({"all": everything, "shallow": plan["shallow"]})
                    else:
                        T.host_swap({"bare": str(lab.bare), "grace": 0})
                    done.add(side)
                except Down:
                    pass
            assert git(co, "status", "--porcelain") == "M src/a.lua" and git(co, "rev-parse", "HEAD") == kept
            git(lab.bare, "fsck", "--connectivity-only", "--no-dangling")
            git(co, "fsck", "--connectivity-only", "--no-dangling")
    assert n > 10


def test_a_backup_that_does_not_match_stops_it(lab, tmp_path, monkeypatch):
    co = lab.checkout()
    (co / "src" / "a.lua").write_bytes(b"mine\n")
    real = SC.ask

    def bad(slot, side, op, out=None, **q):
        got = real(slot, side, op, out=out, **q)
        if op == "files":
            out.seek(0)
            data = out.read() if out.readable() else Path(out.name).read_bytes()
            Path(out.name).write_bytes(data.replace(b"mine\n", b"MINE\n"))
        return got
    monkeypatch.setattr(SC, "ask", bad)
    box = clean(lab, tmp_path, ok=False)
    assert box["step"] == "save" and "not the same as on the slot" in box["why"]


def answers(monkeypatch, op: str, change, side: str = "box"):
    """The slot answers `op` with something else."""
    real = SC.ask

    def ask(slot, side_, op_, out=None, **q):
        got = real(slot, side_, op_, out=out, **q)
        return change(got) or got if (op_, side_) == (op, side) else got
    monkeypatch.setattr(SC, "ask", ask)


@pytest.mark.parametrize("word", ["--", "HEAD", "main", "--all", "abcdef1", "main~3", "", None, "A" * 40])
@pytest.mark.parametrize("where", ["on", "before", "there", "refs", "parents", "parent"])
def test_a_slot_names_commits_by_their_full_id_only(lab, tmp_path, monkeypatch, where, word):
    co = lab.checkout()
    lab.commit("on it now", {"src/slot2.lua": "x"}, NOW - DAY, cwd=co)
    if where in ("on", "before", "there"):
        answers(monkeypatch, "look", lambda got: got["checkouts"][0][where].append(["HEAD", word] if where == "on" else word))
    elif where == "refs":
        answers(monkeypatch, "look", lambda got: got["refs"].append(["refs/heads/x", word]), side="host")
    elif where == "parents":
        answers(monkeypatch, "walk", lambda got: got["parents"].update({str(word): []}))
    else:
        answers(monkeypatch, "walk", lambda got: got["parents"][next(iter(got["parents"]))].append(word))
    box = clean(lab, tmp_path, ok=False)
    assert "named something that is no commit" in box["why"] and box["step"] in ("look", "prove"), box
    assert not {"host.drop", "host.pack", "box.pack"} & set(lab.ops())
    assert not [r for r in lab.refs() if r.startswith("refs/foundry/")]


def test_a_checkout_gets_no_commit_it_only_knows_the_name_of(lab, tmp_path, monkeypatch):
    lab.checkout()
    hers = lab.branch("private", lab.at(2), NOW - DAY)
    answers(monkeypatch, "look", lambda got: got["checkouts"][0]["on"].append(["refs/heads/x", hers]))
    box = clean(lab, tmp_path, ok=False)
    assert box["step"] == "prove"
    assert T.have(str(lab.bare), [hers]) == set() and hers not in lab.refs().values()


def test_a_checkout_that_really_is_on_a_commit_of_this_machine_keeps_it(lab, tmp_path):
    co, hers = lab.checkout(), lab.branch("side", lab.at(2), NOW - DAY)
    git(co, "fetch", "-q", lab._p(lab.ws), "side")
    git(co, "checkout", "-q", "--detach", hers)
    clean(lab, tmp_path)
    assert T.have(str(lab.bare), [hers]) == {hers}
    whole(lab, co)


def test_what_a_slot_sends_has_a_limit(lab, tmp_path, monkeypatch):
    co = lab.checkout()
    (co / "src" / "big.lua").write_bytes(os.urandom(300000))
    monkeypatch.setattr(SC, "STREAM_MAX", 100000)
    box = clean(lab, tmp_path, ok=False)
    assert box["step"] == "save" and "more than there is room for" in box["why"]
    monkeypatch.setattr(SC, "STREAM_MAX", 8 << 30)
    monkeypatch.setattr(SC, "ANSWER_MAX", 100)
    box = clean(lab, tmp_path, ok=False)
    assert box["step"] == "look" and "more than there is room for" in box["why"]
    monkeypatch.setattr(SC, "ANSWER_MAX", 64 << 20)
    monkeypatch.setattr(SC, "ROOM", 1 << 60)
    assert "GB free on the disk" in clean(lab, tmp_path, ok=False)["why"]
    monkeypatch.setattr(SC, "ROOM", 0)
    monkeypatch.setattr(SC, "SAVES_MAX", 10)
    (saves(tmp_path) / "old").mkdir(parents=True)
    (saves(tmp_path) / "old" / "x").write_bytes(b"x" * 11)
    assert "move the whole folder to another place" in clean(lab, tmp_path, ok=False)["why"]


def test_a_saved_file_has_only_ordinary_files_with_safe_names(tmp_path):
    def tar(*members):
        p = tmp_path / "t.tar"
        with tarfile.open(p, "w") as tf:
            for name, kind in members:
                ti = tarfile.TarInfo(name)
                ti.type, ti.linkname, ti.size = kind, "x", 2 if kind == tarfile.REGTYPE else 0
                tf.addfile(ti, io.BytesIO(b"[]"))
        return str(p)
    f = tarfile.REGTYPE
    assert SC._tar(tar(("files/a/b.lua", f), ("manifest.json", f)))[1].keys() == {"a/b.lua"}
    for name, kind in (("files/../x", f), ("/etc/x", f), ("files//x", f), ("files/C:/x", f), ("files/a\\b", f), ("x", f),
                       ("files/", f), ("files/a", tarfile.SYMTYPE), ("files/a", tarfile.LNKTYPE), ("files/a", tarfile.DIRTYPE),
                       ("files/a", tarfile.CHRTYPE), ("files/a", tarfile.FIFOTYPE)):
        with pytest.raises(ValueError):
            SC._tar(tar((name, kind), ("manifest.json", f)))
    for twice in (("files/a", f), ("manifest.json", f)):
        with pytest.raises(ValueError):
            SC._tar(tar(twice, twice))


def test_every_question_names_the_project_and_the_lease_is_renewed(lab, tmp_path, monkeypatch):
    lab.checkout()
    (lab.root / "slot.env").write_text("SLOT_PROJECT=game\n")
    for side, op in (("host", "drop"), ("host", "pack"), ("host", "swap"), ("box", "files"), ("box", "cut")):
        with pytest.raises(SC.Stop, match="serves game, not other"):
            SC.ask({**lab.slot, "asked_for": {"project": "other"}}, side, op, bare=str(lab.bare))
    beats = []
    monkeypatch.setattr(SC, "BEAT_S", 0.05)
    monkeypatch.setattr(slotkeep, "lease", lambda slot, busy, *a, **k: beats.append(busy))
    clean(lab, tmp_path)
    assert beats.count(True) > 2 and beats[0] is False
    n = len(beats)
    time.sleep(0.3)
    assert len(beats) == n


def test_history_that_is_nowhere_any_more_is_named_once_and_the_rest_is_saved(lab, tmp_path):
    """The checkout has only the newest commits of something this machine never had."""
    other = tmp_path / "other"
    git(tmp_path, "init", "-q", "-b", "main", str(other))
    lab.commit("one", {"a": "1"}, NOW - 5 * DAY, cwd=other)
    lab.commit("two", {"a": "2"}, NOW - 4 * DAY, cwd=other)
    co = lab.checkout()
    git(co, "fetch", "-q", "--depth", "1", "--update-shallow", "file://" + ("" if lab._p(other)[0] == "/" else "/") + lab._p(other), "main:refs/heads/strange")
    two = git(co, "rev-parse", "strange")
    box = clean(lab, tmp_path)
    assert box["cut_done"] and box["gaps"] == box["commits"] == 1
    assert "1 commit(s) there start from history that is no longer" in SC.words({**box, "at": NOW}, NOW)
    text = (saves(tmp_path) / "20261222-120000" / "commits.txt").read_text()
    assert f"its history ends at: {two}\n" in text
    whole(lab, co)
    box = clean(lab, tmp_path, stamp="20261223-120000")
    assert box["gaps"] == box["commits"] == 0
    back = read_back(lab, tmp_path, "20261222-120000")
    assert git(back, "show", f"{two}:a") == "2"


def test_a_commit_that_starts_from_gone_history_is_put_into_an_already_cut_copy(lab, tmp_path):
    co = lab.checkout()
    clean(lab, tmp_path)
    other = tmp_path / "other"
    git(tmp_path, "init", "-q", "-b", "main", str(other))
    lab.commit("one", {"a": "1"}, NOW - 5 * DAY, cwd=other)
    two = lab.commit("two", {"a": "2"}, NOW - 4 * DAY, cwd=other)
    git(co, "fetch", "-q", "--depth", "1", "--update-shallow", "file://" + ("" if lab._p(other)[0] == "/" else "/") + lab._p(other), "main:refs/heads/strange")
    box = clean(lab, tmp_path, stamp="20261223-120000")
    assert box["gaps"] == box["commits"] == 1 and T.have(str(lab.bare), [two]) == {two}
    whole(lab, co)


def test_a_commit_that_is_missing_without_a_cut_stops_it(lab, tmp_path):
    """Not the end of a shortened history but a damaged copy."""
    co = lab.checkout()
    a = lab.commit("a", {"src/a1.lua": "1"}, NOW - 3 * DAY, cwd=co)
    lab.commit("b", {"src/b1.lua": "1"}, NOW - 2 * DAY, cwd=co)
    f = co / ".git" / "objects" / a[:2] / a[2:]
    f.chmod(0o600)
    f.unlink()
    box = clean(lab, tmp_path, ok=False)
    assert box["step"] in ("prove",) and "copy is damaged" in box["why"] and "host.drop" not in lab.ops(), box


def test_a_disk_without_room_keeps_the_history_and_says_so(lab, tmp_path):
    co = lab.checkout()
    box = clean(lab, tmp_path, limits={"worth": 1000, "spare": 1 << 60})
    assert not box.get("cut_done") and "GB is free" in box["cut_skipped"]
    assert T.have(str(lab.bare), [lab.at(50)]) and not (lab.bare / T.TMP).exists()
    assert not (co / "docs" / "evidence").exists()                      # the other steps were done
    whole(lab, co)


def test_a_slot_that_is_busy_or_serves_another_project_is_left_alone(lab, tmp_path, monkeypatch):
    lab.checkout()
    monkeypatch.setenv("LAB_BUSY", "0")
    box = clean(lab, tmp_path, ok=False)
    assert box["busy"] and "runs in game-slot-1" in box["why"] and lab.ops() == []
    monkeypatch.setenv("LAB_BUSY", "1")
    (lab.root / "slot-busy.gate.x").write_bytes(b"until=99999999999\n")
    assert clean(lab, tmp_path, ok=False)["busy"]
    (lab.root / "slot-busy.gate.x").unlink()
    from foundry_coordinator import slot_blender
    n, f = slot_blender.local_try(16, "slot-1")
    assert clean(lab, tmp_path, ok=False)["why"] == "a Blender job runs there"
    f.close()
    (lab.root / "slot.env").write_bytes(b"FOUNDRY_PROJECT=other\n")
    assert "serves other" in clean(lab, tmp_path, ok=False)["why"]
    (lab.root / "slot.env").unlink()
    monkeypatch.setenv("LAB_SERVES", "other")
    assert "serves other" in clean(lab, tmp_path, ok=False)["why"]
    assert not {"host.drop", "host.pack"} & set(lab.ops())


def test_it_gives_way_between_two_steps(lab, tmp_path):
    co = lab.checkout()
    way = threading.Event()
    box: dict = {}

    class Box(dict):
        def __setitem__(self, k, v):
            super().__setitem__(k, v)
            if k == "step" and v == "evidence":
                way.set()
    box = Box()
    SC.run(lab.slot, job(lab, tmp_path), box, way)
    assert not box["ok"] and box["busy"] and "a sprint needs the slot" in box["why"]
    assert "host.pack" not in lab.ops()
    whole(lab, co)


def test_a_push_that_arrives_before_the_swap_puts_it_off(lab, tmp_path, monkeypatch):
    co = lab.checkout()
    late = lab.branch("late", lab.at(50), NOW - 49 * DAY)
    real = SC.ask

    def ask(slot, side, op, **q):
        if (side, op) == ("host", "swap"):
            git(lab.ws, "push", "-q", str(lab.bare), f"{late}:refs/heads/blender/ws")
        return real(slot, side, op, **q)
    monkeypatch.setattr(SC, "ask", ask)
    box = clean(lab, tmp_path, ok=False)
    assert box["busy"] and "pushed to the slot meanwhile" in box["why"]
    whole(lab, co)
    assert lab.refs()["refs/heads/blender/ws"] == late
    monkeypatch.setattr(SC, "ask", real)
    clean(lab, tmp_path, stamp="20261223-120000")
    whole(lab, co)


def test_a_lanes_store_and_its_worktree_stay_whole(lab, tmp_path):
    store = lab.dir / "lanes" / "game.git"
    store.parent.mkdir()
    git(lab.dir, "clone", "-q", "--bare", "--shared", str(lab.bare), str(store))
    git(store, "config", "remote.origin.url", lab._p(lab.bare))
    lane = lab.dir / "lanes" / "game" / "lane-1"
    git(store, "worktree", "add", "-q", "--detach", str(lane), lab.at(30))
    c = lab.commit("lane work", {"src/lane.lua": "x"}, NOW, cwd=lane)
    clean(lab, tmp_path, store=lab._p(store))
    whole(lab, store)
    assert git(lane, "rev-parse", "HEAD") == c and git(lane, "status", "--porcelain") == ""
    # what a lane made comes back here, and this machine's copy stays whole
    git(lab.ws, "fetch", "-q", str(store), f"+{c}:refs/heads/from-lane", rc=None)
    git(store, "update-ref", "refs/heads/lane-1", c)
    git(lab.ws, "fetch", "-q", "--no-tags", str(store), "+refs/heads/lane-1:refs/heads/from-lane")
    assert git(lab.ws, "rev-parse", "from-lane") == c and not (lab.ws / ".git" / "shallow").exists()
    git(lab.ws, "fsck", "--connectivity-only", "--no-dangling")


def lane_store(lab) -> Path:
    store = lab.dir / "lanes" / "game.git"
    store.parent.mkdir()
    git(lab.dir, "clone", "-q", "--bare", "--shared", lab._p(lab.bare), str(store))
    (lab.root / "slot.env").write_text(f"SLOT_PROJECT=game\nSLOT_LANES_ROOT={lab._p(store.parent)}\n")
    return store


def test_a_lanes_store_the_container_does_not_show_keeps_the_history(lab, tmp_path):
    co, store = lab.checkout(), lane_store(lab)
    lane = lab.dir / "lanes" / "game" / "lane-1"
    git(store, "worktree", "add", "-q", "--detach", str(lane), lab.at(40))
    box = clean(lab, tmp_path)
    assert "lanes/game.git" in box["cut_skipped"] and "switch them on" in box["cut_skipped"]
    assert "host.pack" not in lab.ops()
    whole(lab, co, store)
    box = clean(lab, tmp_path, store=lab._p(store), stamp="20261223-120000")
    assert box["cut_done"]
    whole(lab, co, store)


def test_an_empty_lanes_store_can_still_start_a_lane_from_before_the_cut(lab, tmp_path, monkeypatch):
    from foundry_coordinator import lane_fetch as LF
    lab.checkout()
    store = lane_store(lab)
    for r in git(store, "for-each-ref", "--format=%(refname)").split():
        git(store, "update-ref", "-d", r)
    clean(lab, tmp_path, store=lab._p(store))
    slot = {**lab.slot, "lanes": True, "lanes_root": lab._p(store.parent)}
    monkeypatch.setattr(LF, "store_url", lambda sl, p: f"ssh://studio@lab.invalid{'' if lab._p(store)[0] == '/' else '/'}{lab._p(store)}")
    for lane, base in (("new", lab.at(1)), ("old", lab.at(45))):
        got = LF.push_base(str(lab.ws), slot, "game", lane, base)
        assert got["ok"], got
        assert git(store, "log", "--format=%H", "-1", f"slot/_base/{lane}") == base
        assert git(store, "rev-list", "--count", f"slot/_base/{lane}")
    whole(lab, store)
    # an end the bare copy got since then is known in the store before the next lane reads it
    late = lab.branch("late", lab.at(50), NOW - DAY)
    assert SL.push_game(lab.slot, str(lab.ws), late, "refs/heads/slot/late").returncode == 0
    assert LF.push_base(str(lab.ws), slot, "game", "late", late)["ok"]
    assert git(store, "log", "--format=%H", "-1", "slot/_base/late") == late
    whole(lab, store)


def test_commits_nothing_leads_to_any_more_are_saved_first(lab, tmp_path):
    """A branch that was pushed over, a stash that was dropped, a commit only a worktree's log names."""
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", lab._p(lab.ws), str(other))
    over = lab.commit("pushed over", {"src/over.lua": "x"}, NOW - DAY, cwd=other)
    git(other, "push", "-q", str(lab.bare), "HEAD:refs/heads/blender/ws")
    git(other, "push", "-q", "--force", str(lab.bare), "HEAD~1:refs/heads/blender/ws")
    co = lab.checkout()
    (co / "src" / "a.lua").write_text("stashed")
    git(co, "stash", "push", "-q", when=NOW - DAY)
    dropped = git(co, "rev-parse", "stash@{0}")
    git(co, "stash", "drop", "-q")
    tree = lab.home / "work" / "side"
    git(co, "worktree", "add", "-q", "--detach", str(tree))
    logged = lab.commit("in a worktree", {"src/w.lua": "x"}, NOW - DAY, cwd=tree)
    git(tree, "reset", "-q", "--hard", "HEAD~1")
    box = clean(lab, tmp_path)
    assert box["cut_done"] and box["damaged"] == 0
    back = tmp_path / "back"
    git(tmp_path, "clone", "-q", "--bare", str(lab.ws), str(back))
    git(back, "fetch", "-q", str(saves(tmp_path) / "20261222-120000" / "commits.bundle"), "refs/saved/*:refs/saved/*")
    assert T.have(str(back), [over, dropped, logged]) == {over, dropped, logged}
    git(back, "fsck", "--full")
    whole(lab, co)
    assert clean(lab, tmp_path, stamp="20261223-120000")["commits"] == 0


def test_a_lone_commit_whose_parent_is_only_on_this_machine_is_saved(lab, tmp_path):
    """Its older history went from the slot in a cut by hand; this machine has it."""
    co, base = lab.checkout(), lab.at(50)
    git(lab.ws, "checkout", "-q", "--detach", base)
    lone = lab.commit("from long ago", {"src/lone.lua": "x"}, NOW - 2 * DAY)
    git(lab.ws, "checkout", "-q", "main")
    clean(lab, tmp_path)
    pack = tmp_path / "one.pack"
    names = git(lab.ws, "rev-list", "--objects", "--no-walk", lone).splitlines()
    import subprocess
    pack.write_bytes(subprocess.run(["git", "-C", str(lab.ws), "pack-objects", "--stdout", "-q"], check=True, capture_output=True,
                                    input="".join(x.split(" ")[0] + "\n" for x in names).encode()).stdout)
    with open(pack, "rb") as f:
        subprocess.run(["git", "-C", str(lab.bare), "index-pack", "--stdin"], stdin=f, check=True, capture_output=True)
    git(lab.ws, "reflog", "expire", "--expire=now", "--all")
    git(lab.ws, "prune", "--expire=now")
    assert T.have(str(lab.ws), [lone]) == set() and T.have(str(lab.bare), [lone, base]) == {lone}
    box = clean(lab, tmp_path, stamp="20261223-120000")
    assert box["commits"] == 1 and T.have(str(lab.ws), [base]) == {base}
    whole(lab, co)


def test_a_branch_from_before_the_cut_does_not_break_the_next_clean_up(lab, tmp_path):
    """The idle Blender checkout is not told of the end that branch brought: the clean-up tells it."""
    co, idle = lab.checkout(), lab.checkout("blender")
    clean(lab, tmp_path)
    late = lab.branch("late", lab.at(50), NOW - DAY)
    assert SL.push_game(lab.slot, str(lab.ws), late, "refs/heads/slot/LATE-1").returncode == 0
    for day in ("23", "24"):
        clean(lab, tmp_path, stamp=f"202612{day}-120000", open=[{"id": "LATE-1", "start": 0, "base": ""}])
        whole(lab, co, idle)
    assert T.have(str(idle), [late]) == {late}


def test_a_stash_from_before_the_cut_can_still_be_used(lab, tmp_path):
    co = lab.checkout()
    (co / "src" / "a.lua").write_text("stashed long ago")
    git(co, "stash", "push", "-q", when=NOW - 45 * DAY)
    assert clean(lab, tmp_path)["cut_done"]
    assert clean(lab, tmp_path, stamp="20261223-120000", now=NOW + 5 * DAY, limits={"worth": 0, "spare": 0, "grace": 0})
    git(co, "stash", "apply", "-q")
    assert (co / "src" / "a.lua").read_text() == "stashed long ago"
    whole(lab, co)


def test_commit_graphs_go_with_the_cut(lab, tmp_path):
    co = lab.checkout()
    lab.commit("on it now", {"src/own.lua": "x"}, NOW - DAY, cwd=co)
    git(lab.bare, "commit-graph", "write", "--reachable", "--split")
    git(co, "commit-graph", "write", "--reachable")
    assert (lab.bare / "objects" / "info" / "commit-graphs").exists() and (co / ".git" / "objects" / "info" / "commit-graph").exists()
    assert clean(lab, tmp_path)["cut_done"]
    assert not list(lab.bare.glob("objects/info/commit-graph*")) and not list(co.glob(".git/objects/info/commit-graph*"))
    whole(lab, co)


def test_the_shorter_copy_does_not_stay_when_the_cut_does_not_happen(lab, tmp_path, monkeypatch):
    co = lab.checkout()
    old = lab.bare / "objects" / "pack" / "tmp_pack_old"
    old.write_bytes(b"x" * 100)
    os.utime(old, (time.time() - 3 * DAY,) * 2)
    real = SC.ask

    def busy(slot, side, op, out=None, **q):
        if (side, op) == ("box", "cut"):
            assert (lab.bare / T.TMP / "plan.json").exists()
            raise SC.Stop("a Blender job runs in it", busy=True)
        return real(slot, side, op, out=out, **q)
    monkeypatch.setattr(SC, "ask", busy)
    assert clean(lab, tmp_path, ok=False)["step"] == "cut"
    assert not (lab.bare / T.TMP).exists() and not old.exists()
    monkeypatch.setattr(SC, "ask", real)
    monkeypatch.setenv("LAB_FAIL", "box.cut")
    assert clean(lab, tmp_path, ok=False)["step"] == "cut"
    assert not (lab.bare / T.TMP).exists() and lab.ops()[-2:] == ["box.still", "host.clear"]
    whole(lab, co)


def test_a_branch_pushed_during_the_swap_goes_and_comes_again(lab, tmp_path, monkeypatch):
    late = lab.branch("late", lab.at(50), NOW - 49 * DAY)
    git(lab.ws, "push", "-q", str(lab.bare), "late:refs/heads/slot/x")
    git(lab.bare, "update-ref", "-d", "refs/heads/slot/x")
    q = {"bare": str(lab.bare), "cut": NOW - 21 * DAY, "holds": {}, "worth": 100, "spare": 0, "grace": 0}
    assert T.host_pack(q)["ready"]
    real = T.no_commit_graph

    def pushed(gitdir):
        git(lab.bare, "update-ref", "refs/heads/slot/x", late)
        real(gitdir)
    monkeypatch.setattr(T, "no_commit_graph", pushed)
    assert T.host_swap(q)["lost"] == ["refs/heads/slot/x"]
    lab.fsck()
    assert SL.push_game(lab.slot, str(lab.ws), late, "refs/heads/slot/x").returncode == 0
    assert lab.refs()["refs/heads/slot/x"] == late
    lab.fsck()


def test_a_step_that_still_runs_there_is_waited_for(lab, tmp_path, monkeypatch):
    lab.checkout()
    asked, over = [], threading.Event()
    real = SC.ask

    def ask(slot, side, op, out=None, **q):
        asked.append(op)
        if asked.count("still") == 3:
            over.set()
            time.sleep(0.3)
        return real(slot, side, op, out=out, **q)
    monkeypatch.setattr(SC, "ask", ask)

    def runs():
        with T.only_one(str(lab.home / "locks" / "foundry-trim.lock"), "x"):
            over.wait(60)
    th = threading.Thread(target=runs)
    th.start()
    time.sleep(0.3)
    SC.settle(lab.slot, "game")
    th.join()
    assert asked.count("still") >= 3 and asked[-1] == "clear"
    monkeypatch.setattr(SC, "ask", lambda *a, **k: (_ for _ in ()).throw(SC.Stop("no answer", broken=True)))
    t0 = time.time()
    SC.settle(lab.slot, "game")                          # a slot that is gone does not hold the lock for ever
    assert time.time() - t0 < 20


def test_a_staged_new_evidence_file_and_a_repository_in_tmp_stay(lab, tmp_path):
    co = lab.checkout()
    new = co / "docs" / "evidence" / "S05" / "new [1].png"
    new.write_bytes(b"new")
    git(co, "add", "-f", "docs/evidence/S05")
    inner = co / "tmp" / "deep" / "repo"
    git(co, "init", "-q", str(inner))
    (inner / "mine.lua").write_text("x")
    (co / "tmp" / "deep" / "junk.txt").write_text("x")
    clean(lab, tmp_path)
    assert new.read_bytes() == b"new" and not (co / "docs" / "evidence" / "S05" / "a.png").exists()
    assert (inner / "mine.lua").exists() and not (co / "tmp" / "deep" / "junk.txt").exists()


def test_the_containers_start_script_has_the_same_functions():
    from foundry_coordinator.slot_blender import EDGE_FN
    text = (Path(SC.__file__).parents[1] / "contrib" / "studio-slot" / "entrypoint.sh").read_text(encoding="utf-8")

    def body(t: str) -> list:
        return [x.strip() for x in t[t.index("au_new() {"):].split("\n}\n") if x.startswith("au_")][:1] + [
            t[t.index("au_edge() {"):].split("\n}\n")[0].strip()]
    assert [x.replace(" ", "") for x in body(text)] == [x.replace(" ", "") for x in body(EDGE_FN)]


def test_a_hand_edits_branch_comes_back_from_a_cleaned_slot(lab, tmp_path):
    co = lab.checkout()
    clean(lab, tmp_path)
    git(co, "checkout", "-q", "-b", "studio-edits/2026-12-22-abcdef01")
    c = lab.commit("hand edit", {"src/a.lua": "mine"}, NOW, cwd=co)
    assert SL.fetch_branch(lab.slot, lab._p(co), str(lab.ws), "studio-edits/2026-12-22-abcdef01", lab.at(0))
    assert git(lab.ws, "rev-parse", "studio-edits/2026-12-22-abcdef01") == c
    assert not (lab.ws / ".git" / "shallow").exists()


# ------------------------------------------------------------------ when it runs

def world(tmp_path, monkeypatch, lab=None):
    from tests.coordinator.test_slotkeep import world as w
    c, P, clk, ran = w(tmp_path / "c", monkeypatch, pct=40)
    P.profile.raw["slots"] = {k: {"container": "au-" + k, "host": "studio@lab.invalid"} for k in ("slot-1", "slot-2")}
    monkeypatch.setattr(SC, "_on", ON)
    asked = []

    def run(slot, job, box, way=None):
        asked.append((slot["id"], job))
        box.update(step="check", ok=True, cut_done=True, cut=job["now"] - 21 * DAY, free_before=2 ** 30, free_after=31 * 2 ** 30)
        box.update(plan.get(slot["id"]) or {})
        box["done"] = 1
    plan: dict = {}
    monkeypatch.setattr(SC, "run", run)
    return c, P, clk, asked, plan


def spin(c, P, clk, seconds=0):
    clk.advance(seconds)
    for _ in range(3):
        slotkeep.tick(c, P, start=lambda f, a: f(*a))
        clk.advance(1)


def test_one_slot_first_then_the_others_then_once_a_day(tmp_path, monkeypatch):
    c, P, clk, asked, plan = world(tmp_path, monkeypatch)
    spin(c, P, clk)
    assert asked == []                                                   # not right after a start
    spin(c, P, clk, 700)
    assert [a[0] for a in asked] == ["slot-1"]
    assert not c.store.locks()
    spin(c, P, clk, 3600)
    assert [a[0] for a in asked] == ["slot-1"]                           # the first one alone for a day
    spin(c, P, clk, 86400)
    spin(c, P, clk, 120)
    assert sorted(a[0] for a in asked) == ["slot-1", "slot-1", "slot-2"]
    said = slotkeep.words(slotkeep.view(c, P)["slot-1"])
    assert "cleaned up" in said and "30.0 GB freed" in said and "history from " in said


def test_it_is_off_when_the_switch_is(tmp_path, monkeypatch):
    c, P, clk, asked, plan = world(tmp_path, monkeypatch)
    automation.set_live(P, "slot_cleanup", False)
    for _ in range(4):
        spin(c, P, clk, 86400)
    assert asked == []


def test_a_failure_is_told_and_a_deep_one_holds_the_others(tmp_path, monkeypatch):
    c, P, clk, asked, plan = world(tmp_path, monkeypatch)
    plan["slot-1"] = {"ok": False, "step": "cut", "why": "git repack ended with 128"}
    c.store.set_meta(f"slot_clean_first:{P.id}", "1")
    spin(c, P, clk)
    spin(c, P, clk, 700)
    spin(c, P, clk, 7200)
    assert [a[0] for a in asked] == ["slot-1"]
    from tests.coordinator.test_slotkeep import events
    n = [e for e in events(c, "operator_notice") if e.get("kind") == "slot_clean"]
    assert len(n) == 1 and "git repack ended with 128" in n[0]["text"] and "cut" in n[0]["title"]
    assert 'clean-up stopped' in slotkeep.words(slotkeep.view(c, P)["slot-1"])
    plan.clear()
    spin(c, P, clk, 86400)
    spin(c, P, clk, 120)
    assert [a[0] for a in asked][:2] == ["slot-1", "slot-1"] and "slot-2" in [a[0] for a in asked]


def test_a_slot_that_keeps_failing_holds_only_itself_back(tmp_path, monkeypatch):
    c, P, clk, asked, plan = world(tmp_path, monkeypatch)
    plan["slot-1"] = {"ok": False, "step": "cut", "why": "git repack ended with 128"}
    c.store.set_meta(f"slot_clean_first:{P.id}", "1")
    spin(c, P, clk)
    spin(c, P, clk, 700)
    for _ in range(2):
        assert "slot-2" not in [a[0] for a in asked]
        spin(c, P, clk, 86400)
        spin(c, P, clk, 120)
    spin(c, P, clk, 120)
    assert [a[0] for a in asked].count("slot-1") == 3 and "slot-2" in [a[0] for a in asked]


def test_a_busy_slot_is_tried_again_soon_and_a_held_one_waits(tmp_path, monkeypatch):
    c, P, clk, asked, plan = world(tmp_path, monkeypatch)
    plan["slot-1"] = {"ok": False, "step": "look", "why": "BUSY: x", "busy": True}
    spin(c, P, clk)
    spin(c, P, clk, 700)
    spin(c, P, clk, 600)
    assert len([a for a in asked if a[0] == "slot-1"]) == 1
    c.store.acquire(["slot:slot-1"], P.id, "T1")
    spin(c, P, clk, 1900)
    assert len([a for a in asked if a[0] == "slot-1"]) == 1
    c.store.release(P.id, "T1", ["slot:slot-1"])
    spin(c, P, clk, 100)
    assert len([a for a in asked if a[0] == "slot-1"]) == 2


def test_a_lock_left_by_a_coordinator_that_stopped_is_let_go(tmp_path, monkeypatch):
    c, P, clk, asked, plan = world(tmp_path, monkeypatch)
    settled = []
    monkeypatch.setattr(SC, "settle", lambda slot, project: settled.append((slot["id"], c.store.locks()[0]["resource"])))
    c.store.acquire(["slot:slot-1"], P.id, SC.CLEANER)
    spin(c, P, clk)
    assert not c.store.locks() and settled == [("slot-1", "slot:slot-1")]       # held until nothing runs there


def test_an_open_sprint_counts_from_its_first_start(tmp_path, monkeypatch):
    c, P, clk, asked, plan = world(tmp_path, monkeypatch)
    rows = [{"task_id": "A-1", "state": "RUNNING", "started_ts": 500.0, "base_sha": "a" * 40, "data": {"queue_ts": 100.0, "task_base": "b" * 40}},
            {"task_id": "A-2", "state": "READY", "started_ts": None, "base_sha": None, "data": {"task_base": "c" * 40}}]
    monkeypatch.setattr(c.store, "tasks", lambda pid: rows)
    got = {x["id"]: x for x in SC.job_for(c, P, "slot-1", P.profile.raw["slots"]["slot-1"])["open"]}
    assert got["A-1"]["start"] == 100 and SC.bases(got["A-1"]) == ["a" * 40, "b" * 40]
    assert got["A-2"]["start"] == 0 and SC.bases(got["A-2"]) == ["c" * 40]


def test_the_first_base_of_an_open_sprint_holds_the_cut_back(lab):
    cut, by = SC.cut_date(str(lab.ws), [{"id": "A-1", "start": NOW, "bases": [lab.at(2), lab.at(45)]}], 21, NOW)
    assert by == "A-1" and cut == NOW - 45 * DAY - SC.MARGIN_S


def test_a_fault_before_it_starts_leaves_no_lock(tmp_path, monkeypatch):
    c, P, clk, asked, plan = world(tmp_path, monkeypatch)
    c.store.set_meta(f"slot_clean_first:{P.id}", "1")
    real = SC.job_for
    monkeypatch.setattr(SC, "job_for", lambda *a: (_ for _ in ()).throw(RuntimeError("database is locked")))
    spin(c, P, clk)
    spin(c, P, clk, 700)
    assert not c.store.locks() and not asked
    monkeypatch.setattr(SC, "job_for", real)
    spin(c, P, clk, 700)
    assert "slot-1" in [a[0] for a in asked] and not c.store.locks()


def test_a_deep_failure_is_not_forgotten_by_a_later_stop(tmp_path, monkeypatch):
    c, P, clk, asked, plan = world(tmp_path, monkeypatch)
    plan["slot-1"] = {"ok": False, "step": "cut", "why": "git repack ended with 128"}
    c.store.set_meta(f"slot_clean_first:{P.id}", "1")
    spin(c, P, clk)
    spin(c, P, clk, 700)
    for step, busy in (("look", False), ("save", True), ("save", True)):
        plan["slot-1"] = {"ok": False, "step": step, "why": "x", "busy": busy}
        spin(c, P, clk, 86400)
        spin(c, P, clk, 120)
        assert "slot-2" not in [a[0] for a in asked]
    from tests.coordinator.test_slotkeep import events
    assert len(events(c, "slot_clean_waits")) == 1                       # the same reason is told once


def test_a_waiting_gate_and_a_waiting_blender_job_end_it_after_its_step(tmp_path, monkeypatch, lab):
    from types import SimpleNamespace

    from foundry_coordinator import slot_blender as SB
    way = threading.Event()
    c = SimpleNamespace(_slotkeep={"game": {"slot-1": {"clean": {"give_way": way}}}})
    SC.wanted(c, None)
    SC.wanted(c, {"resource": "slot:slot-1", "project_id": "game", "task_id": "FIN-1"})
    SC.wanted(c, {"resource": "slot:slot-2", "project_id": "game", "task_id": SC.CLEANER})
    assert not way.is_set()
    SC.wanted(c, {"resource": "slot:slot-1", "project_id": "game", "task_id": SC.CLEANER})
    assert way.is_set()
    cfg = tmp_path / "blender.json"
    assert SB.choose_worker({"pool": [{"id": "slot-1"}]}, str(cfg), 0, slot_probe=lambda w: None) is None
    f = SB._wanted_file("slot-1")
    os.utime(f, (time.time() + 60,) * 2)
    lab.checkout()
    box = clean(lab, tmp_path, ok=False)
    assert box["busy"] and "Blender job waits" in box["why"]


def test_a_track_that_only_waits_for_a_look_does_not_end_a_clean_up():
    """v0.181.424: the slot is no longer kept for it (slotkeep.bound), so nothing gives way to it either."""
    from types import SimpleNamespace
    row = {"name": "go1", "state": "planned", "data": {"slot": "slot-1", "leftover": {"what": "1 commit"}}}
    c = SimpleNamespace(store=SimpleNamespace(tracks=lambda pid: [row]))
    P, way = SimpleNamespace(id="game"), threading.Event()
    st = {"clean": {"box": {}, "give_way": way}}
    SC.tick(c, P, "slot-1", {}, st, NOW)
    assert not way.is_set()
    row["data"]["host"] = "slot-1"                             # an agent lane there keeps it
    SC.tick(c, P, "slot-1", {}, st, NOW)
    assert way.is_set()


def test_a_command_that_was_closed_lets_the_slot_go(tmp_path, monkeypatch):
    c, P, clk, asked, plan = world(tmp_path, monkeypatch)
    settled = []
    monkeypatch.setattr(SC, "settle", lambda slot, project: settled.append(slot["id"]))
    c.store.acquire(["slot:slot-1"], P.id, SC.BY_HAND)
    c.store.set_meta(SC._pid_key(P.id, "slot-1", SC.BY_HAND), SC._me())
    spin(c, P, clk)
    assert c.store.locks() and not settled
    c.store.set_meta(SC._pid_key(P.id, "slot-1", SC.BY_HAND), "0")
    spin(c, P, clk)
    assert not c.store.locks() and settled == ["slot-1"]


def test_the_settings_have_a_default_a_text_and_a_field():
    from foundry_automation import schema
    for k, d in (("slot_cleanup", True), ("slot_history_days", 21)):
        assert schema.AUTOMATION_DEFAULTS[k] == d and schema._AUTO_DESC[k] and schema.find_field(f"automation.{k}") is not None


def test_only_finished_and_named_branches_go():
    j = {"finished": ["A-1"], "blender": ["ws", "live"]}
    f = lambda n: SC.finished("refs/heads/" + n, j)                       # noqa: E731
    assert f("slot/A-1") and f("blender/gone")
    assert not any(f(x) for x in ("slot/_keep", "slot/B-1", "blender/live", "main", "slot/A-1/x", "deploy"))


def test_the_command_needs_one_slot_and_yes(tmp_path, monkeypatch, capsys):
    from foundry_coordinator import cli
    c, P, clk, asked, plan = world(tmp_path, monkeypatch)
    a = type("A", (), {"project": P.id, "kcmd": "clean", "slot": "", "yes": True})()
    assert cli._slot_keep_cmd(c, a) == 2 and asked == []
    a.slot = "slot-1"
    monkeypatch.setattr(slotkeep, "lease", lambda *x, **k: True)
    assert cli._slot_keep_cmd(c, a) == 0 and [x[0] for x in asked] == ["slot-1"]
    assert "30.0 GB freed" in capsys.readouterr().out and not c.store.locks()


# ------------------------------------------------------------------ the host's own copy of the script

def test_the_installed_script_answers_for_one_copy_only(lab, tmp_path):
    import subprocess
    import sys
    q = json.dumps({"op": "look", "bare": "/etc", "project": "game", "side": "box"})
    r = subprocess.run([sys.executable, "-I", T.__file__, "--bare", str(lab.bare)], input=q.encode(), capture_output=True)
    got = json.loads(r.stdout.decode().split(T.MARK, 1)[1])
    assert dict(map(tuple, got["refs"])).keys() == lab.refs().keys()
    for bad in ({"op": "drop", "refs": [["refs/heads/main", "a" * 40]]}, {"op": "drop", "refs": [["refs/heads/slot/_keep", "a" * 40]]},
                {"op": "pack", "cut": 0, "holds": {"refs/heads/main": "a" * 40}}, {"op": "files"}):
        r = subprocess.run([sys.executable, "-I", T.__file__, "--bare", str(lab.bare)], input=json.dumps(bad).encode(), capture_output=True)
        assert r.returncode == 1 and "error" in r.stdout.decode()
    # its margins are not a user's to lower
    r = subprocess.run([sys.executable, "-I", T.__file__, "--bare", str(lab.bare)], capture_output=True, input=json.dumps(
        {"op": "pack", "cut": NOW - 21 * DAY, "holds": {}, "spare": 0, "worth": -1, "grace": 0}).encode())
    got = json.loads(r.stdout.decode().split(T.MARK, 1)[1])
    assert got["need"] >= 2 << 30, got
    for bad in ({"cut": float("nan")}, {"cut": float("inf")}):
        with pytest.raises(T.Fail):
            T.host_pack({"bare": str(lab.bare), "holds": {}, **bad})
    assert "refs/heads/main" in lab.refs() and hashlib


def test_both_settings_are_saved_and_come_back(client):
    """Through the server, as the page sends them."""
    hdr = {"X-Foundry-Automation": "1", "X-Foundry-Actor": "a"}
    url = "/admin/api/automation/projects/animaluprising/"
    d = client.get(url + "draft").json()
    d["doc"].setdefault("settings", {}).setdefault("automation", {}).update(slot_cleanup=False, slot_history_days=35)
    r = client.put(url + "draft", json={"doc": d["doc"], "etag": d["etag"]}, headers=hdr)
    assert r.status_code == 200, r.text
    got = client.get(url + "draft").json()["doc"]["settings"]["automation"]
    assert got["slot_cleanup"] is False and got["slot_history_days"] == 35
    assert {"automation.slot_cleanup", "automation.slot_history_days"} <= {
        c["path"] for c in client.get(url + "diff").json()["changes"]}


def test_the_host_setup_installs_and_removes_the_script():
    text = (Path(__file__).resolve().parents[2] / "contrib/studio-slot/proxmox/setup-host.sh").read_text(encoding="utf-8")
    assert '"$IMG_SRC/foundry_coordinator/slot_trim.py" /usr/local/lib/foundry-slot/slot-trim.py' in text
    assert re.search(r"rm -f [^\n]*/usr/local/lib/foundry-slot/slot-trim\.py", text)


# ------------------------------------------------------------------ what the second review found

def read_back(lab, tmp_path, *stamps) -> Path:
    """A fresh copy of the project with these backup files read into it, in this order."""
    back = tmp_path / f"back{len(list(tmp_path.glob('back*')))}"
    git(tmp_path, "clone", "-q", "--bare", str(lab.ws), str(back))
    for n in stamps:
        SC.end_at(str(back), SC.ends_of(str(saves(tmp_path) / n / "commits.bundle")))
        git(back, "fetch", "-q", str(saves(tmp_path) / n / "commits.bundle"), f"refs/saved/*:refs/s{n}/*")
    return back


@pytest.mark.skipif(os.name == "nt", reason="such names cannot be made on Windows")
def test_the_asset_librarys_links_in_a_blender_checkout_do_not_stop_it(lab, tmp_path):
    from foundry_coordinator import slot_blender
    import subprocess
    lab.checkout()
    co = lab.checkout("blender")
    subprocess.run(["bash", "-c", f'W="{co}"; ' + slot_blender._lib_shim_script()], check=True)
    (co / 'a%5C"b?.txt').write_text("odd")
    before = T.status(str(co))
    assert len([p for _, p in before if p.startswith("C:")]) == 2
    box = clean(lab, tmp_path)
    assert box["files"] == 3 and T.status(str(co)) == before
    with tarfile.open(next(saves(tmp_path).glob("*/*blender.tar"))) as tf:
        names = set(tf.getnames())
    assert names == {"manifest.json", "files/C%3A/Roblox/AssetLibrary", "files/C%3A%5CRoblox%5CAssetLibrary", "files/a%255C%22b%3F.txt"}
    assert clean(lab, tmp_path, stamp="20261223-120000")["files"] == 0


def test_no_two_files_share_a_name_in_the_saved_copy():
    names = ["a:b", "a%3Ab", "a%253Ab", "a/b", "a\\b", "a%5Cb", "a\nb", "ä.png"]
    got = [T.tar_name(n) for n in names]
    assert len(set(got)) == len(names) and all(SC._name_ok(n) for n in got) and T.tar_name("ä.png") == "files/ä.png"


@pytest.mark.parametrize("ages", [(40, 30), (30, 15, 5)])
def test_a_chain_of_the_slots_own_commits_that_the_cut_divides_is_no_problem_later(lab, tmp_path, ages):
    co = lab.checkout()
    git(co, "checkout", "-q", "--detach", lab.at(45))
    own = [lab.commit(f"own {a}", {f"src/own{a}.lua": str(a)}, NOW - a * DAY, cwd=co) for a in ages]
    clean(lab, tmp_path)
    assert T.have(str(co), own[:1]) == set() or len(ages) == 3
    for n, day in enumerate((1, 12, 40), 1):
        lab.commit(f"day +{day}", {"src/a.lua": f"{day}"}, NOW + day * DAY)
        git(lab.ws, "push", "-q", str(lab.bare), "main:refs/heads/slot/_keep")
        extra = lab.commit(f"after {day}", {"src/after.lua": str(day)}, NOW + day * DAY, cwd=co)
        box = clean(lab, tmp_path, stamp=f"2027010{n}-120000", now=NOW + day * DAY)
        own.append(extra)
        assert box["commits"] == 1, box
    whole(lab, co)
    # everything can be read back from the files here, one after another
    back = read_back(lab, tmp_path, "20261222-120000", "20270101-120000", "20270102-120000", "20270103-120000")
    assert T.have(str(back), own) == set(own)
    git(back, "fsck", "--full")


def test_a_backup_made_by_hand_counts_too(lab, tmp_path):
    """The slots were cut by hand once, before this existed: the older half is in that backup only."""
    co = lab.checkout()
    git(co, "checkout", "-q", "--detach", lab.at(45))
    old = lab.commit("old", {"src/o.lua": "1"}, NOW - 40 * DAY, cwd=co)
    new = lab.commit("new", {"src/n.lua": "1"}, NOW - DAY, cwd=co)
    clean(lab, tmp_path)
    assert T.have(str(lab.bare), [new]) == {new}
    hand = tmp_path / "state" / "slot-saves" / "by-hand"
    hand.mkdir()
    shutil.move(str(saves(tmp_path) / "20261222-120000" / "commits.bundle"), str(hand / "slot-branches.bundle"))
    shutil.rmtree(saves(tmp_path))
    git(lab.bare, "rev-parse", new)
    box = clean(lab, tmp_path, stamp="20261230-120000", now=NOW + 60 * DAY)
    assert box["commits"] == 2
    assert T.have(str(read_back(lab, tmp_path, "20261230-120000")), [old, new]) == {old, new}
    # both gone: what is left on the slot is saved, and the gap is named once
    (hand / "slot-branches.bundle").unlink()
    shutil.rmtree(saves(tmp_path))
    box = clean(lab, tmp_path, stamp="20261231-120000", now=NOW + 60 * DAY)
    assert box["commits"] == box["gaps"] == 1
    assert T.have(str(read_back(lab, tmp_path, "20261231-120000")), [old, new]) == {new}
    assert clean(lab, tmp_path, stamp="20270101-120000", now=NOW + 61 * DAY)["gaps"] == 0
    whole(lab, co)


def test_a_new_backup_file_holds_the_new_commits_only(lab, tmp_path):
    co, sizes, own = lab.checkout(), [], []
    for n in range(1, 4):
        own.append(lab.commit(f"own {n}", {f"src/own{n}.bin": os.urandom(100_000)}, NOW - DAY + n, cwd=co))
        assert clean(lab, tmp_path, stamp=f"2026122{n}-120000")["commits"] == 1
        sizes.append((saves(tmp_path) / f"2026122{n}-120000" / "commits.bundle").stat().st_size)
    assert max(sizes) < 1.5 * min(sizes)
    assert T.have(str(read_back(lab, tmp_path, *[f"2026122{n}-120000" for n in (1, 2, 3)])), own) == set(own)
    # a folder somebody deleted: what was in it is saved again, and what needed it too
    shutil.rmtree(saves(tmp_path) / "20261222-120000")
    assert clean(lab, tmp_path, stamp="20261224-120000")["commits"] == 2
    assert T.have(str(read_back(lab, tmp_path, "20261221-120000", "20261224-120000")), own) == set(own)


def test_a_long_row_of_backup_files_starts_anew(lab, tmp_path, monkeypatch):
    monkeypatch.setattr(SC, "CHAIN_MAX", 1)
    co, own = lab.checkout(), []
    for n in range(1, 4):
        own.append(lab.commit(f"own {n}", {f"src/own{n}.lua": str(n)}, NOW - DAY + n, cwd=co))
        clean(lab, tmp_path, stamp=f"2026122{n}-120000")
    assert T.have(str(read_back(lab, tmp_path, "20261223-120000")), own) == set(own)


def test_a_backup_does_not_count_on_a_sprints_branch(lab, tmp_path):
    """The slot built on a sprint's commit; that branch goes from this machine later."""
    base = lab.branch("track/a", "main", NOW - 2 * DAY)
    git(lab.ws, "push", "-q", str(lab.bare), "track/a:refs/heads/slot/A-1")
    co = lab.checkout("game", "slot/A-1")
    own = lab.commit("own", {"src/own.lua": "x"}, NOW - DAY, cwd=co)
    assert clean(lab, tmp_path)["commits"] == 2
    git(lab.ws, "branch", "-D", "track/a")
    git(lab.ws, "reflog", "expire", "--expire=now", "--all")
    git(lab.ws, "prune", "--expire=now")
    assert T.have(str(lab.ws), [base]) == set()
    assert T.have(str(read_back(lab, tmp_path, "20261222-120000")), [base, own]) == {base, own}


def test_a_checkouts_commit_has_a_name_before_its_branch_goes(lab, tmp_path):
    """Also when the history is not cut."""
    git(lab.ws, "push", "-q", str(lab.bare), f"{lab.branch('track/a', 'main', NOW - DAY)}:refs/heads/slot/A-1")
    co = lab.checkout("game", "slot/A-1")
    store = lab.root / "hidden"
    git(lab.root, "clone", "-q", "--bare", "--shared", lab._p(lab.bare), str(store))
    box = clean(lab, tmp_path, finished=["A-1"])
    assert box["branches"] == 1 and not box.get("cut_done") and "hidden" in box["cut_skipped"]
    git(lab.bare, "reflog", "expire", "--expire=now", "--all")
    git(lab.bare, "gc", "-q", "--prune=now")
    whole(lab, co)
    assert git(co, "log", "-1", "--format=%s") == "track/a"


def test_a_checkout_that_is_a_full_copy_is_no_problem(lab, tmp_path):
    co = lab.home / "work" / "game"
    git(lab.home, "clone", "-q", "--no-local", lab._p(lab.bare), lab._p(co))
    git(co, "checkout", "-q", "--detach", "origin/main")
    own = lab.branch("x", "main", NOW - DAY)
    git(lab.ws, "push", "-q", str(lab.bare), "x:refs/heads/blender/ws")
    git(lab.ws, "branch", "-D", "x")
    git(lab.ws, "reflog", "expire", "--expire=now", "--all")
    git(lab.ws, "prune", "--expire=now")
    box = clean(lab, tmp_path)
    assert box["cut_done"] and box["commits"] == 1 and T.have(str(lab.bare), [own]) == {own}
    whole(lab, co)


def test_a_log_that_names_a_commit_without_its_parent_is_no_problem(lab, tmp_path):
    co = lab.checkout()
    a = lab.commit("a", {"src/a1.lua": "1"}, NOW - 3 * DAY, cwd=co)
    b = lab.commit("b", {"src/b1.lua": "1"}, NOW - 2 * DAY, cwd=co)
    git(co, "reset", "-q", "--hard", "origin/main")
    f = co / ".git" / "objects" / a[:2] / a[2:]
    f.chmod(0o600)
    f.unlink()
    loose, bad = T.lone(str(co), [b], ())
    assert b not in loose and a not in loose and isinstance(bad, list)


def test_a_git_without_memory_does_not_make_a_commit_damaged(lab, monkeypatch):
    real = T.git

    def git_(repo, *args, **kw):
        if "--no-walk" in args:
            real.rc = T.git.rc = 128
            T.git.err = "fatal: Out of memory, malloc failed"
            return ""
        out = real(repo, *args, **kw)
        git_.rc, git_.err = real.rc, real.err
        return out
    git_.rc, git_.err = 0, ""
    monkeypatch.setattr(T, "git", git_)
    monkeypatch.setattr(T, "every_commit", lambda repo: {"a" * 40})
    with pytest.raises(T.Fail, match="Out of memory"):
        T.lone(str(lab.bare), [])


def test_a_command_stopped_by_hand_keeps_the_slot_until_its_step_ended(tmp_path, monkeypatch, capsys):
    c, P, clk, asked, plan = world(tmp_path, monkeypatch)
    go = threading.Event()

    def run(slot, job, box, way):
        box["step"] = "pack"
        go.wait(30)
    monkeypatch.setattr(SC, "run", run)
    leases = []
    monkeypatch.setattr(slotkeep, "lease", lambda *x, **k: leases.append(x))

    def say(text):
        if text.endswith("pack ..."):
            raise KeyboardInterrupt
        print(text)
    try:
        with pytest.raises(KeyboardInterrupt):
            SC.by_hand(c, P, "slot-1", {**SL.configured(P.profile)["slot-1"], "id": "slot-1"}, say=say)
        assert [x["resource"] for x in c.store.locks()] == ["slot:slot-1"] and leases == []
        assert "It stays held" in capsys.readouterr().out
    finally:
        go.set()


def test_another_program_leaves_a_running_clean_up_alone(tmp_path, monkeypatch):
    """A `tick` from a shell beside the service."""
    c, P, clk, asked, plan = world(tmp_path, monkeypatch)
    settled = []
    monkeypatch.setattr(SC, "settle", lambda slot, project: settled.append(slot["id"]))
    c.store.acquire(["slot:slot-1"], P.id, SC.CLEANER)
    c.store.set_meta(SC._pid_key(P.id, "slot-1", SC.CLEANER), f"{os.getppid()} {SC.procjob._create_time(os.getppid())}")
    spin(c, P, clk)
    assert c.store.locks() and not settled
    c.store.set_meta(SC._pid_key(P.id, "slot-1", SC.CLEANER), SC._me())      # this one's own, and no thread of it runs
    spin(c, P, clk)
    assert not c.store.locks() and settled == ["slot-1"]


# ------------------------------------------------------------------ what the third review found

def test_a_sprints_branch_that_goes_from_this_machine_later_is_in_the_backup(lab, tmp_path):
    """Its commits are on this machine's branch now, and the cut divides them."""
    git(lab.ws, "checkout", "-q", "-b", "track/a", lab.at(45))
    own = [lab.commit(f"own {a}", {f"src/own{a}.lua": str(a)}, NOW - a * DAY) for a in (40, 30, 5)]
    git(lab.ws, "checkout", "-q", "main")
    git(lab.ws, "push", "-q", str(lab.bare), "track/a:refs/heads/slot/A-1")
    co = lab.checkout("game", "slot/A-1")
    assert clean(lab, tmp_path)["commits"] == 3
    assert T.have(str(lab.bare), own) == {own[1], own[2]}
    git(lab.ws, "branch", "-D", "track/a")
    git(lab.ws, "reflog", "expire", "--expire=now", "--all")
    git(lab.ws, "prune", "--expire=now")
    for n, day in enumerate((1, 30), 1):
        box = clean(lab, tmp_path, stamp=f"2027010{n}-120000", now=NOW + day * DAY)
        assert box["commits"] == box["gaps"] == 0
    assert T.have(str(read_back(lab, tmp_path, "20261222-120000")), own) == set(own)
    whole(lab, co)


def test_a_backup_folder_somebody_deleted_does_not_stop_it_for_good(lab, tmp_path):
    co = lab.checkout()
    git(co, "checkout", "-q", "--detach", lab.at(45))
    own = [lab.commit("own 40", {"src/own40.lua": "40"}, NOW - 40 * DAY, cwd=co)]
    clean(lab, tmp_path, stamp="20261221-120000")
    for n in (2, 3):
        own.append(lab.commit(f"own {n}", {f"src/own{n}.lua": str(n)}, NOW - DAY + n, cwd=co))
        clean(lab, tmp_path, stamp=f"2026122{n}-120000")
    assert T.have(str(lab.bare), own) == set(own[1:]) or T.have(str(lab.bare), own) == set(own)
    clean(lab, tmp_path, stamp="20261224-120000", now=NOW + 15 * DAY)
    shutil.rmtree(saves(tmp_path) / "20261221-120000")
    box = clean(lab, tmp_path, stamp="20261225-120000", now=NOW + 15 * DAY)
    left = T.have(str(lab.bare), own)
    assert box["commits"] == len(left) >= 2
    back = read_back(lab, tmp_path, "20261225-120000")
    assert T.have(str(back), own) == left
    git(back, "fsck", "--full")
    assert clean(lab, tmp_path, stamp="20261226-120000", now=NOW + 15 * DAY)["commits"] == 0
    whole(lab, co)


def test_a_backup_folder_that_was_moved_away_beside_the_others_is_still_read(lab, tmp_path):
    co = lab.checkout()
    git(co, "checkout", "-q", "--detach", lab.at(45))
    own = [lab.commit(f"own {a}", {f"src/own{a}.lua": str(a)}, NOW - a * DAY, cwd=co) for a in (40, 1)]
    clean(lab, tmp_path)
    clean(lab, tmp_path, stamp="20261223-120000", now=NOW + 5 * DAY)
    saves(tmp_path).rename(saves(tmp_path).parent / "slot-1-full")
    box = clean(lab, tmp_path, stamp="20261224-120000", now=NOW + 5 * DAY)
    assert (box["commits"], box["gaps"]) == (2, 0)
    assert T.have(str(read_back(lab, tmp_path, "20261224-120000")), own) == set(own)


def test_two_lines_of_commits_do_not_make_every_backup_file_start_anew(lab, tmp_path, monkeypatch):
    monkeypatch.setattr(SC, "CHAIN_MAX", 3)
    cos, sizes = [lab.checkout(), lab.checkout("blender")], []
    for n in range(8):
        lab.commit(f"own {n}", {f"src/own{n}.bin": os.urandom(100_000)}, NOW - DAY + n, cwd=cos[n % 2])
        assert clean(lab, tmp_path, stamp=f"2026120{n}-120000")["commits"] == 1
        sizes.append((saves(tmp_path) / f"2026120{n}-120000" / "commits.bundle").stat().st_size)
    assert sum(x > 150_000 for x in sizes) <= 2, sizes


def test_a_checkout_of_another_repository_is_not_touched(lab, tmp_path):
    other = tmp_path / "lab" / "root" / "tool.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(other))
    src = tmp_path / "toolsrc"
    git(tmp_path, "init", "-q", "-b", "main", str(src))
    tip = lab.commit("tool", {"t.py": "1"}, NOW - 50 * DAY, cwd=src)
    git(src, "push", "-q", str(other), "main")
    co = lab.checkout()
    tool = lab.home / "work" / "blender-tool"
    git(lab.home, "clone", "-q", "--no-local", lab._p(other), lab._p(tool))
    (tool / "tmp").mkdir()
    (tool / "tmp" / "x").write_text("mine")
    twin = lab.checkout("blender-2")
    git(twin, "config", "remote.origin.url", "https://example.com/game.git")
    game = T.source_of(lab._p(co))              # it reads the game's files, whatever its origin is called
    assert T.of_game(lab._p(twin), game) and not T.of_game(lab._p(tool), game)
    box = clean(lab, tmp_path)
    assert box["cut_done"] and box["commits"] == box["files"] == 0
    shutil.rmtree(other, onerror=SC._force)
    assert git(tool, "log", "-1", "--format=%H") == tip and (tool / "tmp" / "x").exists()
    assert not (tool / ".git" / "objects" / "info" / "alternates").exists() and T.have(str(lab.bare), [tip]) == set()
    whole(lab, co, tool)


def test_a_number_that_another_program_has_now_does_not_hold_the_slot(tmp_path, monkeypatch):
    c, P, clk, asked, plan = world(tmp_path, monkeypatch)
    settled = []
    monkeypatch.setattr(SC, "settle", lambda slot, project: settled.append(slot["id"]))
    for holder in (SC.CLEANER, SC.BY_HAND):
        c.store.acquire(["slot:slot-1"], P.id, holder)
        c.store.set_meta(SC._pid_key(P.id, "slot-1", holder), f"{os.getppid()} 1000.5")      # started long after
        spin(c, P, clk)
        assert not c.store.locks()
    assert settled == ["slot-1", "slot-1"]


# ------------------------------------------------------------------ what the fourth review found

def sent(monkeypatch) -> list:
    """How many bytes each `pack` of a checkout had."""
    real, sizes = SC.ask, []

    def ask(slot, side, op, out=None, **q):
        got = real(slot, side, op, out=out, **q)
        if (side, op) == ("box", "pack"):
            sizes.append(out.tell())
        return got
    monkeypatch.setattr(SC, "ask", ask)
    return sizes


def test_a_slot_sends_only_what_is_not_here_after_the_cut_divided_its_commits(lab, tmp_path, monkeypatch):
    """The game has a big picture of its own. A commit whose parent went with the cut would come with it."""
    lab.commit("big", {"art/big.png": os.urandom(3_000_000)}, NOW - 50 * DAY)
    git(lab.ws, "push", "-q", str(lab.bare), "main:refs/heads/slot/_keep", "main:refs/heads/main")
    co, sizes, own = lab.checkout(), sent(monkeypatch), []
    for n, day in enumerate((0, 1, 2)):
        own.append(lab.commit(f"own {n}", {f"src/own{n}.bin": os.urandom(50_000)}, NOW + day * DAY, cwd=co))
        clean(lab, tmp_path, stamp=f"2027010{n}-120000", now=NOW + day * DAY)
    for n, day in enumerate((22, 23, 24), 3):
        clean(lab, tmp_path, stamp=f"2027010{n}-120000", now=NOW + (day + 0.5) * DAY)
    assert len(T.have(str(lab.bare), own)) < 3 and max(sizes) < 200_000, sizes
    assert T.have(str(read_back(lab, tmp_path, "20270100-120000", "20270101-120000", "20270102-120000")), own) == set(own)
    # and with a gap: neither the answer nor the backup file has the game's files
    del sizes[:]
    shutil.rmtree(saves(tmp_path))
    box = clean(lab, tmp_path, stamp="20270110-120000", now=NOW + 25 * DAY)
    left = T.have(str(lab.bare), own)
    assert box["gaps"] == 1 and box["commits"] == len(left) and max(sizes) < 200_000
    assert (saves(tmp_path) / "20270110-120000" / "commits.bundle").stat().st_size < 200_000
    back = read_back(lab, tmp_path, "20270110-120000")
    assert T.have(str(back), own) == left
    git(back, "fsck", "--full")
    whole(lab, co)


def test_a_checkout_on_a_commit_without_its_parent_sends_only_that(lab, tmp_path, monkeypatch):
    """Somebody fetched only the newest commit of a branch that no other copy has any more."""
    lab.commit("big", {"art/big.png": os.urandom(3_000_000)}, NOW - 50 * DAY)
    git(lab.ws, "push", "-q", str(lab.bare), "main:refs/heads/slot/_keep", "main:refs/heads/main")
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", lab._p(lab.ws), str(other))
    lab.commit("gone", {"src/g1.lua": "1"}, NOW - 5 * DAY, cwd=other)
    tip = lab.commit("tip", {"src/g2.lua": "2"}, NOW - 4 * DAY, cwd=other)
    co, sizes = lab.checkout(), sent(monkeypatch)
    git(co, "fetch", "-q", "--depth", "1", "--update-shallow", "file://" + ("" if lab._p(other)[0] == "/" else "/") + lab._p(other), "main:refs/heads/line")
    box = clean(lab, tmp_path)
    assert (box["commits"], box["gaps"]) == (1, 1) and max(sizes) < 50_000, sizes
    assert T.have(str(lab.bare), [tip]) == {tip} and T.have(str(read_back(lab, tmp_path, "20261222-120000")), [tip]) == {tip}
    whole(lab, co)


def test_a_damaged_backup_file_does_not_count(lab, tmp_path):
    co = lab.checkout()
    git(co, "checkout", "-q", "--detach", lab.at(45))
    own = [lab.commit(f"own {a}", {f"src/own{a}.lua": str(a)}, NOW - a * DAY, cwd=co) for a in (40, 15, 5)]
    clean(lab, tmp_path)
    f = saves(tmp_path) / "20261222-120000" / "commits.bundle"
    data = bytearray(f.read_bytes())
    data[len(data) // 2] ^= 0xFF
    f.write_bytes(bytes(data))
    left = T.have(str(lab.bare), own)
    box = clean(lab, tmp_path, stamp="20261223-120000", now=NOW + DAY)
    assert box["commits"] == len(left) == 2 or box["commits"] == len(left) == 3
    clean(lab, tmp_path, stamp="20270120-120000", now=NOW + 12 * DAY)            # a later cut takes the next one
    assert T.have(str(lab.bare), own) < left
    assert T.have(str(read_back(lab, tmp_path, "20261223-120000")), own) == left
    whole(lab, co)


def test_a_backup_file_that_cannot_be_read_now_stops_it(lab, tmp_path, monkeypatch):
    co = lab.checkout()
    git(co, "checkout", "-q", "--detach", lab.at(45))
    for a in (40, 5):
        lab.commit(f"own {a}", {f"src/own{a}.lua": str(a)}, NOW - a * DAY, cwd=co)
    clean(lab, tmp_path)
    clean(lab, tmp_path, stamp="20261223-120000", now=NOW + DAY)
    real, n = SC.read_in, len([x for x in lab.ops() if x == "host.pack"])
    monkeypatch.setattr(SC, "read_in", lambda *a: "fatal: write error: No space left on device")
    box = clean(lab, tmp_path, ok=False, stamp="20261224-120000", now=NOW + DAY)
    assert box["step"] == "prove" and "No space left" in box["why"] and len([x for x in lab.ops() if x == "host.pack"]) == n
    monkeypatch.setattr(SC, "read_in", real)
    box = clean(lab, tmp_path, stamp="20261225-120000", now=NOW + DAY)
    assert box["gaps"] == box["commits"] == 0


def test_a_checkout_with_the_newest_commits_only_does_not_hide_what_another_one_has(lab, tmp_path):
    other = tmp_path / "other"
    git(tmp_path, "init", "-q", "-b", "main", str(other))
    line = [lab.commit(f"line {a}", {f"l{a}": str(a)}, NOW - a * DAY, cwd=other) for a in (50, 45, 40)]
    url = "file://" + ("" if lab._p(other)[0] == "/" else "/") + lab._p(other)
    co, twin = lab.checkout(), lab.checkout("blender")
    git(co, "fetch", "-q", "--depth", "1", "--update-shallow", url, "main:refs/heads/line")
    git(twin, "fetch", "-q", url, "main:refs/heads/line")
    box = clean(lab, tmp_path)
    assert (box["commits"], box["gaps"]) == (3, 0)
    assert T.have(str(read_back(lab, tmp_path, "20261222-120000")), line) == set(line)


def test_a_merge_with_one_side_partly_there_does_not_stop_it(lab, tmp_path):
    """The backup files are gone, and of the merge's sides one commit is still there by chance."""
    co = lab.checkout()
    git(co, "checkout", "-q", "--detach", lab.at(45))
    a = lab.commit("a", {"src/a1.lua": "1"}, NOW - 40 * DAY, cwd=co)
    b = lab.commit("b", {"src/b1.lua": "1"}, NOW - 39 * DAY, cwd=co)
    git(co, "checkout", "-q", "--detach", lab.at(45))
    c = lab.commit("c", {"src/c1.lua": "1"}, NOW - 39 * DAY, cwd=co)
    git(co, "merge", "-q", "--no-ff", "-m", "m", b, when=NOW - DAY)
    m = git(co, "rev-parse", "HEAD")
    keep = tmp_path / "keep"
    git(tmp_path, "clone", "-q", "--no-local", str(co), str(keep))
    clean(lab, tmp_path)
    clean(lab, tmp_path, stamp="20261223-120000", now=NOW + 15 * DAY)
    assert m in T.have(str(co), [a, b, c, m])
    names = git(keep, "rev-list", "--objects", "--no-walk", b).splitlines()
    import subprocess
    pack = subprocess.run(["git", "-C", str(keep), "pack-objects", "--stdout", "-q"], check=True, capture_output=True,
                          input="".join(x.split(" ")[0] + "\n" for x in names).encode()).stdout
    subprocess.run(["git", "-C", str(co), "unpack-objects", "-q"], input=pack, check=True, capture_output=True)
    shutil.rmtree(saves(tmp_path))
    box = clean(lab, tmp_path, stamp="20270110-120000", now=NOW + 15 * DAY)
    assert box["gaps"] >= 1 and T.have(str(read_back(lab, tmp_path, "20270110-120000")), [m]) == {m}
    whole(lab, co)


# ------------------------------------------------------------------ v0.181.389

def test_a_paused_project_cleans_no_slot_by_itself(tmp_path, monkeypatch):
    c, P, clk, asked, plan = world(tmp_path, monkeypatch)
    c.store.set_project_paused(P.id, True, "operator")
    spin(c, P, clk, 700)
    spin(c, P, clk, 90000)
    assert asked == [] and not c.store.locks()
    slot = {**SL.configured(P.profile)["slot-1"], "id": "slot-1"}
    assert SC.refusal(c, P, "slot-1", slot) == "the project is paused"
    assert SC.refusal(c, P, "slot-1", slot, by_hand=True) == ""      # the owner's own clean-up runs
    c.store.set_project_paused(P.id, False, "operator")
    spin(c, P, clk, 700)
    assert [a[0] for a in asked] == ["slot-1"]


def _evidence_names(co):
    d = co / "docs" / "evidence"
    return sorted(p.name for p in d.iterdir()) if d.exists() else []


def test_by_default_the_clean_up_leaves_every_evidence_file_on_the_slot(lab, tmp_path):
    """v0.181.389: a check may read any sprint's evidence, so nothing of it is left out unless
    the project says so."""
    co = lab.checkout()
    before = _evidence_names(co)
    assert before
    box = clean(lab, tmp_path, evidence=False)
    assert _evidence_names(co) == before and box["evidence"] == "kept"
    assert git(co, "config", "--get", "core.sparseCheckout", rc=None).strip() != "true"
    assert git(co, "status", "--porcelain") == ""


def test_a_checkout_that_was_thinned_is_whole_again_after_the_next_clean_up(lab, tmp_path):
    co = lab.checkout()
    before = _evidence_names(co)
    assert clean(lab, tmp_path)["evidence"] == "left out" and _evidence_names(co) == []
    box = clean(lab, tmp_path, evidence=False)
    assert box["evidence"] == "whole again" and _evidence_names(co) == before
    assert git(co, "status", "--porcelain") == ""
    assert clean(lab, tmp_path, evidence=False)["evidence"] == "kept"


def test_a_gate_finds_all_evidence_also_right_after_an_upgrade(lab, tmp_path, monkeypatch):
    """The slot was thinned by a release before this one: the gate makes its checkout whole
    before it reads it, without waiting for the next clean-up."""
    monkeypatch.delenv(SL.EVIDENCE_ENV, raising=False)
    co = lab.checkout()
    before = _evidence_names(co)
    clean(lab, tmp_path)
    assert _evidence_names(co) == []
    said = SL.history_ready(lab.slot, lab._p(co), "S30")
    assert "gets back the evidence files" in said and _evidence_names(co) == before
    assert SL.history_ready(lab.slot, lab._p(co), "S30") == ""           # once


def test_the_evidence_setting_reaches_the_clean_up_and_the_gate(tmp_path, monkeypatch):
    from foundry_automation import schema
    from foundry_coordinator import studio_calls
    assert schema.AUTOMATION_DEFAULTS["slot_cleanup_evidence"] is False
    assert schema._AUTO_DESC["slot_cleanup_evidence"] and schema.find_field("automation.slot_cleanup_evidence") is not None
    c, P, clk, asked, plan = world(tmp_path, monkeypatch)
    slot = {**SL.configured(P.profile)["slot-1"], "id": "slot-1"}
    assert SC.job_for(c, P, "slot-1", slot)["evidence"] is False
    assert studio_calls.slot_evidence_env(P, slot) == {}
    P.profile.raw.setdefault("automation", {})["slot_cleanup_evidence"] = True
    automation._CACHE.clear()                       # the profile changed under the cached table
    assert SC.job_for(c, P, "slot-1", slot)["evidence"] is True
    assert studio_calls.slot_evidence_env(P, slot) == {SL.EVIDENCE_ENV: "out"}
    assert studio_calls.slot_evidence_env(P, None) == {}


def test_the_evidence_setting_is_saved_and_comes_back(client):
    hdr = {"X-Foundry-Automation": "1", "X-Foundry-Actor": "a"}
    url = "/admin/api/automation/projects/animaluprising/"
    d = client.get(url + "draft").json()
    d["doc"].setdefault("settings", {}).setdefault("automation", {}).update(slot_cleanup_evidence=True)
    r = client.put(url + "draft", json={"doc": d["doc"], "etag": d["etag"]}, headers=hdr)
    assert r.status_code == 200, r.text
    assert client.get(url + "draft").json()["doc"]["settings"]["automation"]["slot_cleanup_evidence"] is True


def test_the_blender_checkouts_stay_as_they_are_found(lab, tmp_path):
    """v0.181.424: only Studio's checkout, where the tests run, is made whole."""
    co, thin, full = lab.checkout(), lab.checkout("blender"), lab.checkout("blender-two")
    before = _evidence_names(co)
    for p in (co, thin):
        git(p, "sparse-checkout", "set", "--no-cone", "/*", "!/docs/evidence/")
        assert _evidence_names(p) == []
    box = clean(lab, tmp_path, evidence=False)
    assert box["evidence"] == "whole again" and _evidence_names(co) == before
    assert _evidence_names(thin) == [] and _evidence_names(full) == before
    assert clean(lab, tmp_path, evidence=False)["evidence"] == "kept" and _evidence_names(thin) == []
    assert clean(lab, tmp_path)["evidence"] == "left out" and _evidence_names(full) == []     # with the setting on


def test_a_checkout_that_cannot_get_its_files_back_does_not_end_the_clean_up(lab, tmp_path, monkeypatch):
    """A thinned slot with a full disk: the steps that free disk still run."""
    lab.checkout()
    real = SC.ask

    def ask(slot, side, op, *a, **q):
        if op == "sparse" and q.get("whole"):
            raise SC.Stop("no space left on device")
        return real(slot, side, op, *a, **q)
    monkeypatch.setattr(SC, "ask", ask)
    box = clean(lab, tmp_path, evidence=False)
    assert box["ok"] is True and box["evidence"] == "not made whole: no space left on device"
    # the board says it
    said = SC.words({**box, "at": NOW}, NOW)
    assert "its evidence files are not made whole: no space left on device" in said
    assert "evidence files" not in SC.words({**box, "evidence": "kept", "at": NOW}, NOW)
    assert box.get("cut_done") or box.get("cut_skipped") or box["step"] == "check"

    def busy(slot, side, op, *a, **q):
        if op == "sparse":
            raise SC.Stop("a gate runs", busy=True)
        return real(slot, side, op, *a, **q)
    monkeypatch.setattr(SC, "ask", busy)
    assert clean(lab, tmp_path, ok=False, evidence=False)["busy"]
