"""v0.181.379, after its review: a machine with the recent history works with a slot under each kind of
key, a new slot's history starts early enough, and a copy counts as whole when git has checked it."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from foundry_coordinator import build_rerun as BR, full_copy as FC, lane_fetch as LF
from foundry_coordinator import slot_clean as SC, slotkeep as SK, slots as SL
from foundry_coordinator import states as S
from tests.coordinator.slot_lab import DAY, NOW, bash, git
from tests.coordinator.test_full_copy_v379 import coordinator, empty, lab, missing, server, step  # noqa: F401

pytestmark = pytest.mark.skipif(not bash(), reason="no bash")
ROOT = Path(__file__).resolve().parents[2]

# the project's git server over ssh, reached with the project's own access (core.sshCommand)
PROJECT = r'''import re, shlex, subprocess, sys
rest = sys.argv[1:]
while rest and rest[0].startswith("-"):
    rest = rest[2:] if rest[0] in ("-o", "-p", "-i") else rest[1:]
if rest[0] != "git@project.invalid":
    sys.exit(255)
a = [re.sub(r"^/(?=[A-Za-z]:/)", "", x) for x in shlex.split(rest[1])]
assert a[0] == "git-upload-pack"
sys.exit(subprocess.run(["git", "upload-pack", a[1]]).returncode)
'''


def text(n: int) -> str:
    return "".join(f"-- line {i} {i * 7919 % 10007} {i * 104729 % 99991}\n" for i in range(3000)) + f"return {n}\n"


def machine(lab, tmp_path) -> Path:                                            # noqa: F811
    """A machine with the recent files only; the project's server is another ssh host."""
    s = server(lab, tmp_path)
    (tmp_path / "project.py").write_text(PROJECT, encoding="utf-8")
    cmd = " ".join(f'"{lab._p(x)}"' for x in (sys.executable, tmp_path / "project.py"))
    ws, p = tmp_path / "ws2", lab._p(s)
    git(tmp_path, "-c", f"core.sshCommand={cmd}", "clone", "-q", "--filter=blob:none", "-b", "main",
        f"ssh://git@project.invalid{'' if p.startswith('/') else '/'}{p}", str(ws))
    git(ws, "config", "core.sshCommand", cmd)
    return ws


def strangers(lab) -> str:                                                      # noqa: F811
    p = lab.dir / "stranger.log"
    return p.read_text() if p.exists() else ""


def big(lab) -> list:                                                           # noqa: F811
    """Four versions of one long text file on the main branch, also on the slot."""
    out = [lab.commit(f"big {i}", {"src/big.lua": text(i)}, NOW - 100 + i) for i in range(4)]
    git(lab.ws, "push", "-q", str(lab.bare), "main:refs/heads/main", "main:refs/heads/slot/_keep")
    return out


def store_of(lab) -> tuple:                                                     # noqa: F811
    store = lab.dir / "lanes" / "game.git"
    store.parent.mkdir()
    git(lab.dir, "clone", "-q", "--bare", "--shared", str(lab.bare), str(store))
    root = lab._p(store.parent)
    return store, {**lab.slot, "lanes": True, "lanes_root": ("" if root.startswith("/") else "/") + root}


def test_a_lanes_changed_file_arrives_where_its_old_version_is_not(lab, tmp_path):  # noqa: F811
    versions = big(lab)
    ws = machine(lab, tmp_path)
    store, slot = store_of(lab)
    wt = lab.dir / "lanes" / "l1"
    git(store, "worktree", "add", "-q", "-b", "track/l1", str(wt), versions[1])
    tip = lab.commit("lane", {"src/big.lua": text(1).replace("line 7 ", "line seven "), "src/new.lua": "1"}, NOW, cwd=wt)
    # a file as it was long ago: the slot takes it for known here
    old = git(ws, "rev-parse", "main~20:src/a.lua")
    git(wt, "update-index", "--add", "--cacheinfo", f"100644,{old},src/again.lua")
    git(wt, "commit", "-q", "-m", "an old file again", when=NOW + 1)
    last = git(wt, "rev-parse", "HEAD")
    got = LF.fetch(str(ws), slot, "slot-1", "game", "l1")
    assert got["ok"] and got["tip"] == last, got
    assert git(ws, "show", "refs/heads/track/l1:src/big.lua") == git(wt, "show", f"{tip}:src/big.lua")
    r = subprocess.run(["git", "-C", str(ws), "rev-list", "--objects", "--missing=print", "track/l1", "^main"],
                       capture_output=True, text=True)
    assert r.returncode == 0 and "?" not in r.stdout                           # all of it is here
    assert strangers(lab) == ""
    assert LF.fetch(str(ws), slot, "slot-1", "game", "l1")["moved"] is False


def test_a_whole_copy_fetches_a_lane_as_before(lab, monkeypatch):               # noqa: F811
    versions = big(lab)
    store, slot = store_of(lab)
    git(store, "branch", "track/l1", versions[2])
    seen, real = [], LF._git
    monkeypatch.setattr(LF, "_git", lambda cwd, args, *a: seen.append(args[0]) or real(cwd, args, *a))
    assert LF.fetch(str(lab.ws), slot, "slot-1", "game", "l1")["ok"]
    assert seen[0] == "fetch" and "fetch-pack" not in seen and "--no-thin" not in SL._whole_files(str(lab.ws))


def test_a_push_from_the_recent_files_needs_no_old_version(lab, tmp_path):      # noqa: F811
    versions = big(lab)
    git(lab.ws, "push", "-q", "--force", str(lab.bare), f"{versions[0]}:refs/heads/main", f"{versions[0]}:refs/heads/slot/_keep")
    ws = machine(lab, tmp_path)
    r = SL.push_game(lab.slot, str(ws), versions[3], "refs/heads/slot/_keep")
    assert r.returncode == 0, r.stdout
    lab.fsck()
    store, slot = store_of(lab)
    got = LF.push_base(str(ws), slot, "game", "l2", versions[2])
    assert got["ok"], got
    assert strangers(lab) == ""


def limited(lab, monkeypatch) -> dict:                                          # noqa: F811
    monkeypatch.setenv("LAB_LIMITED", "1")
    git(lab.bare, "config", "receive.shallowUpdate", "true")                    # setup-host.sh, foundry-slot.sh
    return {**lab.slot, "limited": True}


@pytest.mark.parametrize("part", [False, True])
def test_a_users_own_key_fills_a_new_slot_with_the_recent_history(lab, tmp_path, monkeypatch, part):  # noqa: F811
    ws = machine(lab, tmp_path) if part else lab.ws
    empty(lab)
    slot = limited(lab, monkeypatch)
    r = SL.push_game(slot, str(ws), git(ws, "rev-parse", "HEAD"), "refs/heads/slot/_keep")
    assert r.returncode == 0, r.stdout
    assert 15 < len(git(lab.bare, "rev-list", "slot/_keep").split()) < 25
    c = lab.commit("mine", {"src/m.lua": "1"}, NOW, cwd=ws)
    r = SL.push_game(slot, str(ws), c, "refs/heads/slot/_keep")
    assert r.returncode == 0 and lab.refs()["refs/heads/slot/_keep"] == c, r.stdout
    lab.fsck()
    assert not (lab.dir / "refused.log").exists() and strangers(lab) == ""


@pytest.mark.parametrize("part", [False, True])
def test_a_slot_that_does_not_say_what_it_has_still_gets_the_push(lab, tmp_path, monkeypatch, part):  # noqa: F811
    ws = machine(lab, tmp_path) if part else lab.ws
    before = missing(ws)

    def silent(*a, **k):
        raise ValueError("git ls-remote: no answer")
    monkeypatch.setattr(SL, "named", silent)
    head = lab.commit("mine", {"src/m.lua": "1"}, NOW, cwd=ws)
    r = SL.push_game(lab.slot, str(ws), head, "refs/heads/slot/_keep")
    assert r.returncode == 0, r.stdout
    assert not (lab.bare / "shallow").exists() and lab.at(50) in git(lab.bare, "rev-list", "slot/_keep").split() + [lab.at(50)]
    assert len(git(lab.bare, "rev-list", "slot/_keep").split()) == 62           # its older history is still there
    lab.fsck()
    SL._filled.clear()
    empty(lab)
    r = SL.push_game(lab.slot, str(ws), head, "refs/heads/slot/_keep")
    assert r.returncode == 0, r.stdout
    assert 15 < len(git(lab.bare, "rev-list", "slot/_keep").split()) < 25
    if part:
        assert before - missing(ws) < 60                                        # the window's files, not all


def test_the_slots_host_makes_a_moved_copy_that_takes_the_recent_history():
    for f in ("setup-host.sh", "foundry-slot.sh"):
        sh = (ROOT / "contrib" / "studio-slot" / "proxmox" / f).read_text(encoding="utf-8")
        at = sh.index("git init -q --bare -b master")
        assert "receive.shallowUpdate true" in sh[at:at + 500], f


# ---------------------------------------------------------------- where a new slot's history starts

def project(lab, monkeypatch, tasks, days=21):                                  # noqa: F811
    c = SimpleNamespace(store=SimpleNamespace(tasks=lambda pid: tasks))
    P = SimpleNamespace(id="game", profile=SimpleNamespace(workspace=str(lab.ws), branch="main", raw={}))
    monkeypatch.setattr(SK, "auto_get", lambda P, k: days)
    return c, P


def open_sprint(lab, day) -> dict:                                              # noqa: F811
    return {"task_id": "A-1", "state": "RUNNING", "started_ts": NOW - day * DAY + 60, "base_sha": lab.at(day), "data": {}}


def test_a_new_slots_history_reaches_an_open_sprints_start(lab, monkeypatch):   # noqa: F811
    done = {**open_sprint(lab, 55), "task_id": "D-1", "state": sorted(S.TERMINAL)[0]}
    c, P = project(lab, monkeypatch, [open_sprint(lab, 40), done])
    since = SK.history_from(c, P)
    assert since == NOW - 40 * DAY - SC.MARGIN_S
    empty(lab)
    assert SK.keep_fresh(lab.slot, str(lab.ws), "main", since)["ok"]
    got = set(git(lab.bare, "rev-list", "slot/_keep").split())
    assert lab.at(40) in got and lab.at(50) not in got
    c, P = project(lab, monkeypatch, [], days=5)
    assert SK.history_from(c, P) == NOW - 5 * DAY


def test_a_first_gate_uses_the_projects_days_and_the_open_sprints(lab, tmp_path, monkeypatch):  # noqa: F811
    from foundry_coordinator import studio_calls as C
    c, P = project(lab, monkeypatch, [open_sprint(lab, 9)], days=5)
    env = C.slot_history_env(c, P, lab.slot)
    assert C.slot_history_env(c, P, {"id": "here"}) == {}                       # a slot on this machine
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    empty(lab)
    a = SimpleNamespace(slot_repo="/home/work/game", worktree=str(lab.ws), task="A-1", head=lab.at(0), container="game-slot-1",
                        checkout_timeout=60, sync="", studio_id="")
    monkeypatch.setattr(SL, "history_ready", lambda *x: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):                                      # as far as the push
        SL._run_gate(a, lab.slot)
    got = set(git(lab.bare, "rev-list", "slot/A-1").split())
    assert lab.at(9) in got and lab.at(14) not in got
    src = Path(C.__file__).read_text(encoding="utf-8")
    assert src.count("slot_history_env(self.c, P,") == 2                        # both places that start a slot's run


def test_a_date_no_one_can_work_out_is_the_projects_days(lab, monkeypatch):     # noqa: F811
    c, P = project(lab, monkeypatch, [])
    c.store.tasks = lambda pid: (_ for _ in ()).throw(RuntimeError("database is locked"))
    assert SK.history_from(c, P) == NOW - 21 * DAY


# ---------------------------------------------------------------- the whole copy

def test_a_copy_fetched_whole_later_counts_after_its_check(lab, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(FC, "_days", lambda P: 0)                               # also with the weekly check off
    ws = machine(lab, tmp_path)
    c, P = coordinator(ws)
    step(c, P)
    git(ws, "config", "--unset", "remote.origin.partialclonefilter")            # one of the two commands only
    FC._seen.clear()
    assert FC.view(c.store, P)["whole"] is False
    step(c, P, FC.SETTLE_S + 1)
    got = step(c, P, 60)
    assert [x.get("kind", "") for x in got] == [""] and "are not here" in got[0]["why"]   # it lacks files: no fault to tell
    assert FC.view(c.store, P) == {"whole": False}
    git(ws, "fetch", "-q", "--refetch", "--no-filter", "origin")
    step(c, P, DAY)
    assert step(c, P, 60)[0]["ok"] is True
    assert FC.view(c.store, P)["whole"] is True and FC.view(c.store, P)["ok"] is True
    n = len(c.store.events)
    step(c, P, 9 * DAY)                                                         # the switch is off: no more
    assert step(c, P, 60) == [] and len(c.store.events) == n
    git(ws, "config", "remote.origin.partialclonefilter", "blob:none")          # and back again
    step(c, P, 700)
    assert FC.view(c.store, P) == {"whole": False} and FC.record(c.store, "game") == {}


def odd_commit(lab) -> str:                                                     # noqa: F811
    """A commit an old tool wrote with a time zone git does not take."""
    raw = git(lab.ws, "cat-file", "commit", "HEAD").replace("+0000", "+51800") + "\n"
    r = subprocess.run(["git", "-C", str(lab.ws), "hash-object", "-t", "commit", "-w", "--literally", "--stdin"],
                       input=raw.encode(), capture_output=True)
    c = r.stdout.decode().strip()
    git(lab.ws, "update-ref", "refs/heads/odd", c)
    return c


def test_how_an_old_commit_was_written_is_no_fault(lab):                        # noqa: F811
    odd_commit(lab)
    r = subprocess.run(["git", "-C", str(lab.ws), "fsck", "--full"], capture_output=True, text=True)
    assert r.returncode == 1 and "badTimezone" in r.stderr + r.stdout
    assert FC.check(str(lab.ws)) == ""
    lose(lab)
    assert "missing blob" in FC.check(str(lab.ws)) and "badTimezone" not in FC.check(str(lab.ws))


def lose(lab) -> str:                                                           # noqa: F811
    import stat
    blob = git(lab.ws, "rev-parse", "HEAD~30:src/a.lua")
    f = lab.ws / ".git" / "objects" / blob[:2] / blob[2:]
    f.chmod(stat.S_IREAD | stat.S_IWRITE)
    f.unlink()
    return blob


def test_the_same_fault_is_read_once_a_week(lab, monkeypatch):                  # noqa: F811
    monkeypatch.setattr(FC, "_days", lambda P: 7.0)
    lose(lab)
    reads, real = [], FC._git
    monkeypatch.setattr(FC, "_git", lambda repo, *a, **k: (a[0] == "fsck" and reads.append(1)) or real(repo, *a, **k))
    c, P = coordinator(lab.ws)
    step(c, P)
    step(c, P, FC.SETTLE_S + 1)
    got = step(c, P, 60)
    assert len(reads) == 2                                                      # a new fault is looked at twice
    assert "one copy" not in got[1]["text"] and "backup" in got[1]["text"]
    step(c, P, DAY)
    step(c, P, 60)
    assert len(reads) == 3
    for _ in range(6):
        step(c, P, DAY)
        step(c, P, 60)
    assert len(reads) == 3
    step(c, P, DAY)
    step(c, P, 60)
    assert len(reads) == 4 and [k for k, _ in c.store.events].count("operator_notice") == 1


def test_a_check_that_did_not_end_says_nothing_about_the_copy(lab, monkeypatch):       # noqa: F811
    monkeypatch.setattr(FC, "_days", lambda P: 7.0)
    c, P = coordinator(lab.ws)
    step(c, P)
    step(c, P, FC.SETTLE_S + 1)
    step(c, P, 60)
    before = FC.record(c.store, P.id)
    assert before["ok"] is True
    reads, real = [], FC._git

    def slow(repo, *a, **k):
        if a[0] == "fsck":
            reads.append(1)
            raise subprocess.TimeoutExpired(a, 1)
        return real(repo, *a, **k)
    monkeypatch.setattr(FC, "_git", slow)
    step(c, P, 7 * DAY)
    got = step(c, P, 60)
    now = FC.record(c.store, P.id)
    assert {k: now[k] for k in before} == before and "did not end" in got[0]["text"] and len(got) == 1
    assert FC.view(c.store, P)["ok"] is True and "operator_notice" not in [k for k, _ in c.store.events]
    step(c, P, 3600)
    assert len(reads) == 1
    step(c, P, DAY)
    assert len(reads) == 2                                                      # tried again


def test_a_check_ends_with_the_coordinator(lab, monkeypatch):                   # noqa: F811
    from foundry_coordinator import procjob
    seen = []
    monkeypatch.setattr(procjob, "run", lambda cmd, **kw: seen.append([x for x in cmd if x in ("fsck", "rev-list")])
                        or subprocess.run(cmd, **kw))
    assert FC.check(str(lab.ws)) == "" and seen == [["fsck"]]


def test_a_copy_on_standby_is_checked_too():
    from foundry_coordinator import engine
    src = Path(engine.__file__).read_text(encoding="utf-8")
    at = src.index("gate.on_standby(pid):")
    assert "full_copy" in src[at:src.index("continue", at)]


def test_a_build_run_again_reaches_a_slot_with_a_shortened_history(lab, tmp_path):  # noqa: F811
    from tests.coordinator.test_slot_clean_v378 import clean
    old = lab.branch("old", lab.at(41), NOW - 40 * DAY)
    lab.checkout()
    clean(lab, tmp_path)

    class Pushed(Exception):
        pass

    class Raw(dict):                                                            # what it asks for next
        def get(self, k, d=None):
            raise Pushed
    prof = SimpleNamespace(id="game", workspace=str(lab.ws), raw=Raw(a=1))
    p = {"slot": lab.slot, "commit": old[:12], "args": [], "script_copy": "", "script_path": ""}
    with pytest.raises(Pushed):
        BR.run(prof, str(tmp_path / "state"), "game", "OLD-1", "run-1", "again-1", p)
    assert lab.refs().get("refs/heads/" + BR.BRANCH) == old
    lab.fsck()


def test_what_only_the_slot_has_arrives_without_the_old_versions_here(lab, tmp_path):  # noqa: F811
    """The clean-up's backup and Studio's own edits: files the slot sent, with the project's access."""
    from tests.coordinator.test_slot_clean_v378 import clean, saves
    versions = big(lab)
    ws = machine(lab, tmp_path)
    co = lab.checkout()
    git(co, "checkout", "-q", "-b", "studio-edits/e1", versions[1])
    mine = lab.commit("mine", {"src/big.lua": text(1).replace("line 7 ", "line seven ")}, NOW, cwd=co)
    want = git(co, "show", f"{mine}:src/big.lua")
    assert SL.fetch_branch(lab.slot, lab._p(co), str(ws), "studio-edits/e1", versions[1])
    assert git(ws, "show", "studio-edits/e1:src/big.lua") == want
    other = lab.commit("other", {"src/big.lua": text(1).replace("line 9 ", "line nine ")}, NOW + 1, cwd=co)
    lab.ws = ws
    assert clean(lab, tmp_path)["commits"] >= 1
    [bundle] = saves(tmp_path).glob("*/commits.bundle")
    assert other in git(ws, "bundle", "list-heads", str(bundle))
    assert strangers(lab) == ""


@pytest.mark.skipif(sys.platform != "win32", reason="the Windows slot's own script")
@pytest.mark.parametrize("cut", [False, True])
def test_a_windows_slots_lane_store_borrows_its_copy(lab, tmp_path, cut):      # noqa: F811
    from tests.coordinator.test_slot_clean_v378 import clean
    if cut:
        clean(lab, tmp_path)
    ps = (ROOT / "install" / "slot.ps1").read_text(encoding="utf-8")
    a = ps.index("    if (-not (Test-Path $store)) {\n")
    store, f = tmp_path / "lanes.git", tmp_path / "s.ps1"
    f.write_text("$ErrorActionPreference = 'Stop'\nfunction Die($m) { Write-Output $m; exit 1 }\nfunction Warn($m) { Die $m }\n"
                 + ps[ps.index("function Test-Exit("):ps.index("function Get-LinkCount(")]
                 + f"$mirror = '{lab.bare}'\n$store = '{store}'\n" + ps[a:ps.index('    Ok "copy $mirror; lane store $store"', a)],
                 encoding="utf-8")
    r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(f)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    git(store, "fsck", "--full", "--no-dangling")
    assert git(store, "rev-parse", "main") == git(lab.bare, "rev-parse", "main") and not list((store / "objects" / "pack").glob("*.pack"))
    assert (store / "shallow").exists() is cut
