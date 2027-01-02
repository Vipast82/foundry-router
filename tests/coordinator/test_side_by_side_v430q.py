"""Sprints side by side in a project that is not a game (v0.181.434, tracks/plain.py): a made-up
project with a small script as its test command and a stand-in for the agent, through the engine's own
tick. Every repository is a throwaway one."""
from __future__ import annotations

import os
import textwrap

import pytest

import foundry_platform as _plat
from foundry_automation import project_kind as PK
from foundry_coordinator import states as S
from foundry_coordinator.adapters import git as G
from foundry_coordinator.tracks import folders, landing, plain
from foundry_coordinator.tracks import merge as MERGE
from foundry_coordinator.tracks.manager import TrackError
from tests.coordinator.helpers import (FakeFoundry, by_task, coordinator, git, make_repo, run_until,
                                       write_ok, write_profile)
from tests.stand_in import stand_in

TASKS = [{"id": "M1", "title": "main one", "spec": "Write src/m1.txt.", "scope": ["src/m1.txt"]},
         {"id": "M2", "title": "main two", "spec": "Write src/m2.txt.", "scope": ["src/m2.txt"]},
         {"id": "A1", "title": "beside", "spec": "Write src/a1.txt.", "scope": ["src/a1.txt", "docs/a1.md"]},
         {"id": "B1", "title": "beside too", "spec": "Write src/b1.txt.", "scope": ["src/b1.txt", ".env"]},
         {"id": "C1", "title": "same file", "spec": "Write src/m1.txt.", "scope": ["src/m1.txt"]}]
# red when the files m1 and b1 are both there: each sprint is right alone, both together are not
PROVE = textwrap.dedent('''\
    import os, sys
    bad = [f for f in ("src/m1.txt", "src/a1.txt", "src/b1.txt")
           if os.path.isfile(f) and "OK" not in open(f).read()]
    if os.path.isfile("never_both") and os.path.isfile("src/m1.txt") and os.path.isfile("src/b1.txt"):
        bad.append("m1 and b1 together")
    print("\\n".join("FAIL: " + b for b in bad) or "ALL PASS")
    sys.exit(1 if bad else 0)
    ''')
OTHER = [{"backend": "elsewhere", "model": "m", "source": "cloud"}]
LOCAL = [{"backend": "strata", "model": "q", "source": "local"}]
CLAUDE = [{"backend": "meridian", "model": "c", "source": "subscription"}]


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


class Router(FakeFoundry):
    """FakeFoundry that also says which models a persona has."""
    routes: object = OTHER
    stop: dict = {}

    def persona_info(self, persona, client=""):
        if isinstance(self.routes, Exception):
            raise self.routes
        return None if self.routes is None else {"name": persona, "exists": True, "routes": self.routes}

    def usage_hold(self, persona, **_):
        return self.stop


class Env:
    def __init__(self, tmp, at_once=3, agents=4, publish="none", scripts=None, files=None, extra="", software=""):
        self.tmp, self.clock, self.router = tmp, Clock(), Router()
        self.root, self.remote = make_repo(tmp, "tool", TASKS, {
            "prove.py": PROVE, ".gitignore": ".env\n__pycache__/\n.venv/\nbuild/\n", "README.md": "x\n", **(files or {})})
        checks = ('[[verify.checks]]\nname = "prove"\ncommand = ["{python}", "prove.py"]\npass_regex = "^ALL PASS$"\n'
                  f'[adapter]\nmodule = "{PK.ADAPTER}"\n[software]\nkind = "blank"\nacceptance = "off"\n'
                  + (f"sprints_at_once = {at_once}\n" if at_once else "") + software)
        self.path = write_profile(tmp, "tool", self.root, checks=checks, publish=publish, review=False,
                                  extra=f"[automation]\nmax_agents = {agents}\n" + extra)
        text = self.path.read_text().replace('"docs", "art"', '"docs", ".env"')
        self.path.write_text(text)
        self.scripts = {"tool": by_task(scripts or {t["id"]: write_ok(t["scope"][0]) for t in TASKS})}
        self.profiles, self.foundry = [self.path], {"tool": self.router}
        self.c = self.engine()

    def engine(self):
        """A coordinator on the same records: also what a restart is."""
        self.c = coordinator(self.tmp, self.profiles, self.scripts, clock=self.clock, max_writers=None,
                             foundry=self.foundry)
        return self.c

    @property
    def P(self):
        return self.c.projects["tool"]

    def track(self, name, *sprints):
        self.c.tracks.create(self.P, name, list(sprints))
        return self.c.tracks.start(self.P, name, "owner")

    def row(self, name):
        return self.c.store.track("tool", name)

    def state(self, tid):
        return (self.c.store.task("tool", tid) or {}).get("state")

    def main(self):
        return git(self.root, "rev-parse", "main")

    def until(self, pred, limit=60):
        return run_until(self.c, pred, limit)

    def merged(self, *names, limit=60):
        return self.until(lambda: all(self.row(n)["state"] == "merged" for n in names), limit)

    def alerts(self, word=""):
        return [e["detail"] for e in self.c.store.events("tool", 500)
                if e["kind"] == "operator_notice" and word in str(e["detail"])]

    def quiet_folder(self):
        """Main's folder is its commit: what git names, and every file's text."""
        return git(self.root, "status", "--porcelain")

    def folder_gone(self, name, limit=400):
        import time
        for _ in range(limit):
            self.c.tick()
            self.clock.t += 400
            if self.row(name)["data"].get("worktree_removed"):
                return not os.path.lexists(self.row(name)["worktree"])
            time.sleep(0.02)
        return False


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(G, "HOOKS_OFF", {})
    return lambda **kw: Env(tmp_path, **kw)


def writers(c, pid="tool"):
    return sorted(l["task_id"] for l in c.store.locks()
                  if l["resource"].startswith("writer:") and l["project_id"] == pid)


def text_of(root, rel):
    with open(os.path.join(root, *rel.split("/")), encoding="utf-8") as f:
        return f.read()


# ------------------------------------------------------------------------------ side by side

def test_two_tracks_and_the_main_sprint_at_once(env):
    e = env(at_once=3)
    before = e.main()
    e.c.approve("tool", "M1", [], "owner")
    e.track("one", "A1")
    e.track("two", "B1")
    most, folders_ = 0, {}
    for _ in range(60):
        e.c.tick()
        most = max(most, len(writers(e.c)))
        for n in ("one", "two"):
            folders_[n] = e.row(n)["worktree"]
        if e.state("M1") == S.COMPLETE and all(e.row(n)["state"] == "merged" for n in ("one", "two")):
            break
    assert most == 3 and len(set(folders_.values())) == 2
    assert e.state("M1") == S.COMPLETE and {e.row(n)["state"] for n in folders_} == {"merged"}
    assert e.main() != before and e.quiet_folder() == ""
    assert {f: text_of(e.root, f"src/{f}.txt").strip() for f in ("m1", "a1", "b1")} == dict.fromkeys(("m1", "a1", "b1"), "OK")
    for n in folders_:
        d = e.row(n)["data"]
        assert d["gate"]["checks"] == {"prove": "PASS"} or d["gate"]["checks"]["prove"] == "PASS"
        assert not d.get("candidate") and not d.get("landing")
        assert e.folder_gone(n)
        assert git(e.root, "rev-parse", f"refs/heads/track/{n}")          # the branch stays
    assert not [b for b in git(e.root, "branch", "--list").split() if b.startswith("merge-check")]


def test_as_delivered_one_sprint_runs_and_no_track_is_made(env):
    e = env(at_once=0)
    assert PK.settings(e.P)["sprints_at_once"] == 1 == plain.number(e.P)
    with pytest.raises(TrackError, match="one sprint at a time"):
        e.c.tracks.create(e.P, "one", ["A1"])
    assert e.c.store.tracks("tool") == [] and not os.path.exists(os.path.join(e.root, ".tracks"))
    for t in ("M1", "M2"):
        e.c.approve("tool", t, [], "owner")
    most = 0
    for _ in range(40):
        e.c.tick()
        most = max(most, len(writers(e.c)))
    assert most == 1 and {e.state(t) for t in ("M1", "M2")} == {S.COMPLETE}


def test_the_projects_number_counts_the_main_sprint_and_its_tracks(env):
    e = env(at_once=2, agents=6)
    e.track("one", "A1")
    e.track("two", "B1")
    e.c.approve("tool", "M1", [], "owner")
    most = 0
    for _ in range(60):
        e.c.tick()
        most = max(most, len(writers(e.c)))
    assert most == 2 and e.state("M1") == S.COMPLETE and e.row("one")["state"] == e.row("two")["state"] == "merged"


def test_max_agents_of_the_pc_holds(env):
    e = env(at_once=8, agents=2)
    e.track("one", "A1")
    e.track("two", "B1")
    e.c.approve("tool", "M1", [], "owner")
    most = 0
    for _ in range(60):
        e.c.tick()
        most = max(most, len(e.c.store.q("SELECT 1 FROM locks WHERE resource LIKE 'writer:%'")))
    assert most == 2 and e.merged("one", "two")


def test_back_at_one_the_running_tracks_are_finished(env):
    e = env(at_once=3)
    e.track("one", "A1")
    e.track("two", "B1")
    e.c.tick()
    e.P.profile.raw["software"]["sprints_at_once"] = 1
    e.c.tracks.refresh_track_profiles(e.P)
    e.c.approve("tool", "M1", [], "owner")
    with pytest.raises(TrackError, match="one sprint at a time"):
        e.c.tracks.create(e.P, "three", ["M2"])
    assert e.merged("one", "two", limit=120) and e.until(lambda: e.state("M1") == S.COMPLETE)


def test_what_a_track_needs_is_said_before_it_is_made(env):
    e = env()
    with pytest.raises(TrackError, match="without a slot"):
        e.c.tracks.create(e.P, "one", ["A1"], slot="slot-1")
    (e.root / "tasks.json").write_text(text_of(e.root, "tasks.json").replace('"A1"', '"A9"'))
    with pytest.raises(TrackError, match="A9 is not committed"):
        e.c.tracks.create(e.P, "one", ["A9"])
    git(e.root, "checkout", "--", "tasks.json")
    e.P.profile.raw["software"]["fresh_copy"] = False
    with pytest.raises(TrackError, match="fresh_copy"):
        e.c.tracks.create(e.P, "one", ["A1"])
    assert e.c.store.tracks("tool") == []


def test_the_proposal_reads_the_task_file_only(env):
    e = env(at_once=2, agents=8, files={"docs/progress/Z9_PLAN.md": "# Z9\nneeds studio, blender, audio\n"})
    an = e.c.tracks.analyze(e.P)
    assert sorted(an["sprints"]) == ["A1", "B1", "C1", "M1", "M2"]
    assert {tuple(x["needs"]) for x in an["sprints"].values()} == {()}
    assert any({"C1", "M1"} == {s["a"], s["b"]} for s in an["serial"])       # both change one file: one chain
    plan = e.c.tracks.propose(e.P)
    assert plan["agents"] == 2 and len(plan["tracks"]) == 1
    assert "Studio" not in str(plan)


# -------------------------------------------------------------- what stops one track stops only it

def test_a_red_gate_leaves_main_alone_and_is_told(env):
    e = env(files={"never_both": "x\n"})
    e.track("two", "B1")
    e.track("one", "A1")
    e.c.approve("tool", "M1", [], "owner")
    assert e.until(lambda: e.row("two")["state"] == "failed" and e.row("one")["state"] == "merged"
                   and e.state("M1") == S.COMPLETE, 90)
    assert not os.path.exists(os.path.join(e.root, "src", "b1.txt")) and e.quiet_folder() == ""
    assert "b1" not in git(e.root, "log", "--name-only", "--format=", "main")
    row = e.row("two")
    assert os.path.isdir(row["worktree"]) and git(e.root, "rev-parse", "refs/heads/track/two")
    told = e.alerts("track two stopped")
    assert len(told) == 1 and "merge gate red" in told[0]["text"] and "Other sprints go on" in told[0]["text"]
    assert e.state("B1") == S.COMPLETE                       # not opened again by itself: the Lead is off
    for _ in range(5):
        e.c.tick()
    assert len(e.alerts("track two stopped")) == 1


def test_a_conflict_stops_that_track_alone(env):
    e = env()
    e.scripts["tool"] = by_task({"M1": write_ok("src/m1.txt"), "A1": write_ok("src/a1.txt"),
                                 "C1": write_ok("src/m1.txt", "OK by C1")})
    e.engine()
    e.track("conf", "C1")
    e.track("one", "A1")
    e.c.approve("tool", "M1", [], "owner")
    assert e.until(lambda: (e.row("conf")["data"].get("decision") or {}).get("status") == "open"
                   and e.row("one")["state"] == "merged", 90)
    assert text_of(e.root, "src/m1.txt").strip() == "OK" and e.quiet_folder() == ""
    assert git(e.row("conf")["worktree"], "status", "--porcelain", "--untracked-files=no") == ""


def test_documents_alone_are_tested_too(env):
    e = env(scripts={"A1": write_ok("docs/a1.md")})
    e.track("one", "A1")
    assert e.merged("one")
    assert e.row("one")["data"]["gate"]["checks"]["prove"] == "PASS"


# ----------------------------------------------------------------------------- the main folder

def test_the_owners_changes_wait_and_are_never_touched(env):
    e = env()
    e.track("one", "A1")
    assert e.until(lambda: e.state("A1") == S.COMPLETE)
    (e.root / "README.md").write_text("mine\n")
    for _ in range(4):
        e.c.tick()
    assert e.row("one")["state"] == "merging" and "README.md" in e.row("one")["data"]["merge_wait"]
    assert text_of(e.root, "README.md") == "mine\n"
    git(e.root, "checkout", "--", "README.md")
    assert e.merged("one")


@pytest.mark.parametrize("ignored", [False, True])
def test_a_file_of_the_owner_that_git_does_not_hold_is_not_written_over(env, ignored):
    rel = ".env" if ignored else "src/b1.txt"

    def brings_it(ctx):
        return {"writes": {"src/b1.txt": "OK"}, "commit": "B1: work",
                "final": '```coordinator-report\n{"status": "DONE", "summary": "did it"}\n```'}
    e = env(scripts={"B1": brings_it})
    e.track("two", "B1")
    assert e.until(lambda: e.state("B1") == S.COMPLETE)
    wt = e.row("two")["worktree"]
    if ignored:
        with open(os.path.join(wt, ".env"), "w", encoding="utf-8") as f:
            f.write("KEY=theirs\n")
        git(wt, "add", "-f", ".env")
        git(wt, "commit", "-q", "-m", "B1: settings")
    mine = e.root / rel
    mine.parent.mkdir(exist_ok=True)
    mine.write_text("mine\n")
    before = e.main()
    for _ in range(12):
        e.c.tick()
        e.clock.t += 120
    row = e.row("two")
    assert row["state"] == "merging" and e.main() == before and mine.read_text() == "mine\n"
    assert rel in row["data"]["merge_wait"] and not row["data"].get("landing")
    told = e.alerts("cannot merge")
    assert len(told) == 1 and rel in told[0]["text"] and "Move or rename yours" in told[0]["text"]
    assert e.quiet_folder() == ("" if ignored else "?? src/b1.txt" if (e.root / "src" / "m1.txt").exists() else "?? src/")
    mine.unlink()
    e.clock.t += 120
    assert e.merged("two") and e.row("two")["data"].get("ff_blocked") is None


FOUR = {**{t["id"]: write_ok(t["scope"][0]) for t in TASKS},
        "C1": lambda ctx: {"writes": {"src/m1.txt": "OK more"}, "commit": "C1: work", "final":
                           '```coordinator-report\n{"status": "DONE", "summary": "did it"}\n```'}}


def main_sprints(e, meanwhile=lambda: None):
    """Four main sprints that follow each other at once; `meanwhile` is done while the second is at work. How many had
    ended when the track was merged."""
    todo = ["M1", "M2", "A1", "C1"]
    for tid in todo:
        e.c.approve("tool", tid, [], "owner")
    for _ in range(160):
        if e.state("M2") == S.IMPLEMENTING:
            meanwhile()
        e.c.tick()
        e.clock.t += 61
        if e.row("two")["state"] == "merged":
            return sum(e.state(t) == S.COMPLETE for t in todo)
    raise AssertionError([(t, e.state(t)) for t in todo] + [e.row("two")["data"]])


def test_once_the_file_is_moved_the_merge_has_its_turn_at_the_next_gap(env):
    e = env(scripts=FOUR, extra="landing_drain_minutes = 5\n")
    e.track("two", "B1")
    assert e.until(lambda: e.state("B1") == S.COMPLETE)
    wt, mine = e.row("two")["worktree"], e.root / ".env"           # git ignores it, so no main sprint minds
    with open(os.path.join(wt, ".env"), "w", encoding="utf-8") as f:
        f.write("KEY=theirs\n")
    git(wt, "add", "-f", ".env")
    git(wt, "commit", "-q", "-m", "B1: settings")
    mine.write_text("mine\n")
    for _ in range(12):
        e.c.tick()
        e.clock.t += 61
    d = e.row("two")["data"]
    assert d["ff_names"] == [".env"] and d["ff_blocked"]

    def move():
        if mine.exists() and mine.read_text() == "mine\n":
            os.replace(mine, e.tmp / "his.env")
    assert main_sprints(e, move) == 2
    assert mine.read_text().strip() == "KEY=theirs" and e.row("two")["data"].get("ff_names") is None
    assert e.until(lambda: e.state("C1") == S.COMPLETE, 120) and e.quiet_folder() == ""


def test_a_file_a_program_held_does_not_keep_the_merge_for_last(env, monkeypatch):
    e = env(scripts=FOUR, extra="landing_drain_minutes = 5\n")
    real, held = landing._run, [True]

    def run(cwd, *args, **kw):
        if "--ff-only" not in args or not held:
            return real(cwd, *args, **kw)
        out = real(cwd, "rev-parse", "--verify", "-q", "no-such-thing")
        out.stderr = "error: unable to unlink old 'src/keep.txt': Invalid argument\n"
        return out
    monkeypatch.setattr(landing, "_run", run)
    e.track("two", "B1")
    assert e.until(lambda: e.state("B1") == S.COMPLETE)
    for _ in range(12):
        e.c.tick()
        e.clock.t += 61
    assert "a program has it open" in e.row("two")["data"]["merge_wait"]
    assert main_sprints(e, held.clear) == 2 and e.quiet_folder() == ""


def half(e, monkeypatch, err, held="src/m1.txt", stop=False):
    """git as it ends when a program holds `held`: every other file of the track is written, main is not moved."""
    real = landing._run

    def run(cwd, *args, **kw):
        if "--ff-only" not in args:
            return real(cwd, *args, **kw)
        tip = args[-1]
        for p, _, new in landing._changes(cwd, "HEAD", tip):
            full = os.path.join(cwd, *p.split("/"))
            if p == held:
                continue
            if not new:
                os.remove(full)
                continue
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w", encoding="utf-8", newline="") as f:
                f.write(real(cwd, "cat-file", "blob", new).stdout)
        if stop:
            raise KeyboardInterrupt
        out = real(cwd, "rev-parse", "no-such-thing")
        out.stderr = err
        return out
    monkeypatch.setattr(landing, "_run", run)
    return real


FILES = {"src/m1.txt": "OK old\n", "src/old.txt": "going\n", "src/keep.txt": "old\n"}


def much(ctx):
    return {"writes": {"src/m1.txt": "OK new", "src/keep.txt": "new", "src/made/b1.txt": "OK"},
            "commit": "B1: work", "final": '```coordinator-report\n{"status": "DONE", "summary": "did it"}\n```'}


def wide(env):
    """A finished track that changes two files and makes one in a new folder."""
    e = env(scripts={"B1": much}, files=FILES)
    path = e.root / "tasks.json"
    path.write_text(path.read_text().replace('"src/b1.txt"', '"src/m1.txt", "src/keep.txt", "src/made/", "src/b1.txt"'))
    git(e.root, "commit", "-qam", "scope")
    e.track("two", "B1")
    assert e.until(lambda: e.state("B1") == S.COMPLETE)
    return e


def as_it_was(e):
    return (e.quiet_folder() == "" and text_of(e.root, "src/m1.txt") == "OK old\n"
            and text_of(e.root, "src/keep.txt") == "old\n" and not os.path.exists(os.path.join(e.root, "src", "made")))


def test_a_held_file_leaves_the_folder_as_it_was_and_is_named(env, monkeypatch):
    e = wide(env)
    before = e.main()
    with monkeypatch.context() as m:
        half(e, m, "error: unable to unlink old 'src/m1.txt': Invalid argument\n")
        for _ in range(12):
            e.c.tick()
            e.clock.t += 120
            assert as_it_was(e)
        row = e.row("two")
        assert e.main() == before and row["state"] == "merging" and not row["data"].get("landing")
        assert "src/m1.txt" in row["data"]["merge_wait"] and "a program has it open" in row["data"]["merge_wait"]
        told = e.alerts("cannot merge")
        assert len(told) == 1 and "uncommitted" not in told[0]["text"] and "Close that program" in told[0]["text"]
    assert e.merged("two") and text_of(e.root, "src/keep.txt").strip() == "new" and e.quiet_folder() == ""


def test_a_stop_in_the_middle_of_the_landing_is_made_good_at_the_next_start(env, monkeypatch):
    e = wide(env)
    with monkeypatch.context() as m:
        half(e, m, "", stop=True)
        with pytest.raises(KeyboardInterrupt):
            for _ in range(12):
                e.c.tick()
        assert not as_it_was(e)
        (e.root / "src" / "mine.txt").write_text("the owner's\n")        # his, made meanwhile
        (e.root / "src" / "keep.txt").write_text("changed by him\n")     # no longer the track's text
        assert e.row("two")["data"]["landing"]
        assert e.c.tracks.merger.checks_busy(e.P) == "two"               # no main sprint starts on it
    e.engine()
    plain.tick(e.c, e.P)
    e.clock.t += landing.STILL_S
    plain.tick(e.c, e.P)
    assert not e.row("two")["data"].get("landing") and not os.path.exists(os.path.join(e.root, "src", "made"))
    assert text_of(e.root, "src/mine.txt") == "the owner's\n" and text_of(e.root, "src/keep.txt") == "changed by him\n"
    git(e.root, "checkout", "--", "src/keep.txt")
    assert e.merged("two") and text_of(e.root, "src/mine.txt") == "the owner's\n"


def stopped(e, monkeypatch):
    """The coordinator ends while git is in the middle of a landing."""
    with monkeypatch.context() as m:
        half(e, m, "", stop=True)
        with pytest.raises(KeyboardInterrupt):
            for _ in range(12):
                e.c.tick()
    e.engine()


def without(monkeypatch, what, answer):
    """git as it is, but for the calls `what` names."""
    real = landing._run

    def run(cwd, *args, **kw):
        out = real(cwd, *args, **kw)
        if what(args, kw):
            out.returncode, out.stdout, out.stderr = answer
        return out
    monkeypatch.setattr(landing, "_run", run)


@pytest.mark.parametrize("what", ["unreadable", "no comparison"])
def test_a_half_landing_stays_open_until_it_is_known(env, monkeypatch, what):
    e = wide(env)
    stopped(e, monkeypatch)
    before = e.main()
    with monkeypatch.context() as m:
        if what == "unreadable":
            without(m, lambda a, kw: "hash-object" in a and "src/keep.txt" in kw.get("data", ""), (128, "", "no"))
        else:
            without(m, lambda a, kw: a[0] == "diff", (128, "", "fatal: bad object"))
        for _ in range(12):
            e.c.tick()
            e.clock.t += 120
        d = e.row("two")["data"]
        assert d["landing"] and e.main() == before and e.row("two")["state"] == "merging"
        assert ("src/keep.txt (it cannot be read now)" if what == "unreadable" else "bad object") in d["merge_wait"]
        told = e.alerts("cannot merge")
        assert len(told) == 1 and "uncommitted" not in told[0]["text"]
        e.c.approve("tool", "M2", [], "owner")
        e.c.tick()
        assert writers(e.c) == []                                # nobody works on a half landing
    assert e.merged("two") and e.quiet_folder() == "" and text_of(e.root, "src/keep.txt").strip() == "new"


def test_the_first_look_at_what_lands_gets_no_answer(env, monkeypatch):
    e = wide(env)
    before = e.main()
    with monkeypatch.context() as m:
        without(m, lambda a, kw: a[0] == "diff", (128, "", "fatal: bad object"))
        for _ in range(6):
            e.c.tick()
            e.clock.t += 61
        assert e.main() == before and as_it_was(e) and "bad object" in e.row("two")["data"]["merge_wait"]
        assert not e.row("two")["data"].get("landing")
    assert e.merged("two")


def test_gits_own_lock_file_is_named(env, monkeypatch):
    e = wide(env)
    stopped(e, monkeypatch)
    lock = e.root / ".git" / "index.lock"
    lock.write_text("")
    for _ in range(12):
        e.c.tick()
        e.clock.t += 120
    told = e.alerts("cannot merge")
    assert len(told) == 1 and f"delete {lock}" in told[0]["text"] and "Close" not in told[0]["text"]
    assert e.row("two")["data"]["landing"]
    lock.unlink()
    e.c.tick()
    e.clock.t += landing.STILL_S
    assert e.merged("two") and e.quiet_folder() == ""


def test_nothing_is_touched_while_git_is_still_at_work(env, monkeypatch):
    """The coordinator was stopped alone: the git it started holds its lock, goes on, and ends."""
    e = wide(env)
    stopped(e, monkeypatch)
    lock, made = e.root / ".git" / "index.lock", e.root / "src" / "made" / "b1.txt"
    lock.write_text("")
    rec = dict(e.row("two")["data"]["landing"])
    assert str(lock) in landing.put_back(e.P, rec) and made.exists()
    for _ in range(4):
        plain.tick(e.c, e.P)
        e.clock.t += 60
    assert e.row("two")["data"]["landing"] and made.exists() and "still be at work" in e.row("two")["data"]["merge_wait"]
    lock.unlink()
    plain.tick(e.c, e.P)                          # the lock went a moment ago: main moves now
    assert made.exists()
    with monkeypatch.context() as m:              # and a git that starts just after that look
        real = landing._run

        def run(cwd, *a, **kw):
            if "rm" in a:
                lock.write_text("")
            return real(cwd, *a, **kw)
        m.setattr(landing, "_run", run)
        assert "index.lock" in landing.put_back(e.P, rec)
    assert made.exists()
    lock.unlink()
    git(e.root, "read-tree", "--reset", "-u", "refs/heads/track/two")
    git(e.root, "update-ref", "refs/heads/main", "refs/heads/track/two")
    at = e.main()
    plain.tick(e.c, e.P)
    assert not e.row("two")["data"].get("landing") and made.exists() and e.quiet_folder() == ""
    assert e.merged("two") and e.main() == at


def test_a_half_written_file_is_named_and_left(env, monkeypatch):
    e = wide(env)
    stopped(e, monkeypatch)
    (e.root / "src" / "keep.txt").write_bytes(b"ne")
    for _ in range(3):
        e.c.tick()
        e.clock.t += landing.STILL_S
    d = e.row("two")["data"]
    assert not d.get("landing") and text_of(e.root, "src/keep.txt") == "ne"
    told = [x for x in e.alerts("git checkout -- <file>")]
    assert len(told) == 1 and "src/keep.txt" in told[0]["text"] and "src/made" not in told[0]["text"]
    git(e.root, "checkout", "--", "src/keep.txt")
    assert e.merged("two")


def test_line_ends_do_not_hide_what_is_the_tracks(env, monkeypatch):
    """A text file that is committed with the line ends it has on disk."""
    e = wide(env)
    wt = e.row("two")["worktree"]
    with open(os.path.join(wt, "src", "keep.txt"), "wb") as f:
        f.write(b"one\r\ntwo\r\n")
    git(wt, "-c", "core.autocrlf=false", "commit", "-qam", "B1: line ends")
    with monkeypatch.context() as m:
        half(e, m, "error: unable to unlink old 'src/m1.txt': Invalid argument\n")
        real = landing._run
        m.setattr(landing, "_run", lambda cwd, *a, **kw: real(cwd, *(("-c", "core.autocrlf=true") if a[0] == "hash-object"
                                                                  else ()), *a, **kw))
        for _ in range(4):
            e.c.tick()
            e.clock.t += 61
            assert as_it_was(e)
        assert e.alerts("look at") == []
    assert e.merged("two")


def test_a_folder_that_became_a_file_comes_back(env):
    """v0.181.434: what the track brought goes before main's files come back."""
    e = env(files={"src/a/one.txt": "one\n"})
    base = e.main()
    git(e.root, "checkout", "-qb", "other")
    git(e.root, "rm", "-rq", "src/a")
    (e.root / "src").mkdir(exist_ok=True)
    (e.root / "src" / "a").write_text("a file now\n")
    git(e.root, "add", "-A")
    git(e.root, "commit", "-qm", "other")
    tip = git(e.root, "rev-parse", "HEAD")
    git(e.root, "symbolic-ref", "HEAD", "refs/heads/main")          # the files of the track, and main has not moved
    rec = {"base": base, "tip": tip, "dirs": [], "there": []}
    assert landing.put_back(e.P, rec) == "" and rec["odd"] == []
    assert text_of(e.root, "src/a/one.txt") == "one\n" and e.quiet_folder() == ""


@pytest.mark.skipif(not _plat.is_windows(), reason="only Windows holds an open file")
def test_a_file_that_is_really_held(env):
    e = wide(env)
    with open(e.root / "src" / "m1.txt", encoding="utf-8"):
        for _ in range(4):
            e.c.tick()
            e.clock.t += 61
        assert as_it_was(e) and "src/m1.txt" in e.row("two")["data"]["merge_wait"]
    e.clock.t += 61
    assert e.merged("two")


def test_a_new_coordinator_after_every_step_of_a_merge(env):
    e = env(publish="push")
    e.track("one", "A1")
    e.track("two", "B1")
    e.c.approve("tool", "M1", [], "owner")
    for _ in range(90):
        e.c.tick()
        if e.state("M1") == S.COMPLETE:
            e.scripts["tool"] = by_task({t["id"]: write_ok(t["scope"][0]) for t in TASKS})
            e.clock.t += 5
        if all(e.state(t) == S.COMPLETE for t in ("M1", "A1", "B1")):
            e.engine()                                     # only merging is left: stop and start each time
            if all(e.row(n)["state"] == "merged" for n in ("one", "two")):
                break
    assert {e.row(n)["state"] for n in ("one", "two")} == {"merged"} and e.quiet_folder() == ""
    assert e.until(lambda: git(e.remote, "rev-parse", "main") == e.main(), 10)


def test_a_rebase_left_half_way_is_done_again(env):
    e = env(files={"src/m1.txt": "OK\n"})
    e.scripts["tool"] = by_task({"A1": write_ok("src/a1.txt")})
    e.engine()
    e.track("one", "A1")
    assert e.until(lambda: e.state("A1") == S.COMPLETE)
    wt = e.row("one")["worktree"]
    (e.root / "other.txt").write_text("x\n")
    git(e.root, "add", "other.txt")
    git(e.root, "commit", "-qm", "owner")
    r = landing._run(wt, "-c", "sequence.editor=true", "rebase", "--exec", "exit 1", "main")
    assert r.returncode != 0 and "rebase" in landing._run(wt, "status").stdout
    assert e.merged("one") and not e.row("one")["data"].get("decision")
    assert os.path.isfile(e.root / "src" / "a1.txt") and os.path.isfile(e.root / "other.txt")


def test_hooks_run_at_the_landing_only_when_the_project_wants_them(env):
    e = env(software='git_hooks = "off"\n')
    hook = e.root / ".git" / "hooks" / "post-merge"
    hook.parent.mkdir(exist_ok=True)
    stand_in(hook, "#!/bin/sh\necho x > hook_ran\n")
    e.track("one", "A1")
    assert e.merged("one") and not os.path.exists(e.root / "hook_ran")
    e.P.profile.raw["software"]["git_hooks"] = "run"
    e.track("two", "B1")
    assert e.merged("two") and os.path.exists(e.root / "hook_ran")


# --------------------------------------------------------------------------------- the push

def test_a_finished_track_is_pushed_at_once(env):
    e = env(publish="push")
    e.track("one", "A1")
    assert e.merged("one")
    assert git(e.remote, "rev-parse", "main") == e.main() == e.row("one")["merged_sha"]
    assert not (e.row("one")["data"].get("after") or {}).get("push")


def test_without_a_remote_nothing_is_pushed_and_nobody_is_told(env):
    e = env(publish="push")
    e.scripts["tool"] = by_task({"A1": write_ok("src/a1.txt")})
    git(e.root, "remote", "remove", "origin")
    e.engine()
    e.track("one", "A1")
    assert e.merged("one")
    for _ in range(20):
        e.c.tick()
        e.clock.t += 900
    assert not (e.row("one")["data"].get("after") or {}).get("push") and e.alerts() == []


def test_the_push_waits_for_a_main_sprint_that_is_not_approved(env):
    """Its commit is on main before its review: it goes out with its own push, and the track with it."""
    from tests.coordinator.helpers import review_json
    e = env(publish="push", at_once=2)
    path = e.path.read_text().replace("[review]\nrequired = false", "[review]\nrequired = true")
    assert "required = true" in path
    e.path.write_text(path)
    good = {"M1": False}

    def reviewer(packet):
        if "task M1" in packet.splitlines()[0] and not good["M1"]:
            return review_json(packet, "CHANGES_REQUIRED", [{
                "id": "F1", "severity": "high", "file": "src/m1.txt", "line": 1, "summary": "a key is in it", "title": "t",
                "detail": "a key is in it", "evidence": "x", "recommendation": "y"}])
        return review_json(packet)
    e.router.reviewer = reviewer
    n = []

    def m1(ctx):
        n.append(1)
        return write_ok("src/m1.txt", f"OK {len(n)}")(ctx)
    e.scripts["tool"] = by_task({"M1": m1, "A1": write_ok("src/a1.txt")})
    e.engine()
    first = git(e.remote, "rev-parse", "main")
    e.c.approve("tool", "M1", [], "owner")
    assert e.until(lambda: e.state("M1") == S.CHANGES_REQUIRED)
    e.c.store.update_task("tool", "M1", state=S.PAUSED)           # it does not go on for now
    e.track("one", "A1")
    assert e.merged("one")
    for _ in range(8):
        e.c.tick()
        e.clock.t += 61
    a = e.row("one")["data"]["after"]
    assert git(e.remote, "rev-parse", "main") == first
    assert a["push_why"] == "main sprint M1 is not approved yet" and not a.get("push_n") and e.alerts("is not pushed yet") == []
    good["M1"] = True
    e.c.store.update_task("tool", "M1", state=S.CHANGES_REQUIRED)
    assert e.until(lambda: e.state("M1") == S.COMPLETE, 90)
    e.clock.t += 61
    e.c.tick()
    assert git(e.remote, "rev-parse", "main") == e.main() and not (e.row("one")["data"].get("after") or {}).get("push")


def test_a_push_that_fails_is_tried_again(env):
    e = env(publish="push")
    gone = str(e.remote) + ".away"
    e.track("one", "A1")
    assert e.until(lambda: e.state("A1") == S.COMPLETE)
    os.rename(e.remote, gone)
    assert e.merged("one")
    a = e.row("one")["data"]["after"]
    assert a["push"] == e.main() and a["push_n"] >= 1 and a["push_why"]
    for _ in range(12):
        e.c.tick()
        e.clock.t += 900
    assert len(e.alerts("is not pushed yet")) == 1
    os.rename(gone, e.remote)
    assert e.until(lambda: git(e.remote, "rev-parse", "main") == e.main(), 5)
    assert not (e.row("one")["data"].get("after") or {}).get("push")


# --------------------------------------------------------------------------------- the seats

def beside(e, **res):
    """A second project on the same PC that is a game, with its own limits."""
    root, _ = make_repo(e.tmp, "game", TASKS)
    lim = "[resources]\n" + "".join(f"{k} = {v!r}\n".replace("'", '"') for k, v in res.items())
    e.profiles.append(write_profile(e.tmp, "game", root, publish="none", review=False, extra=lim))
    e.scripts["game"] = by_task({})
    e.foundry["game"] = Router()
    e.engine()


def seat(e, tid, res):
    return sorted(r for r in e.c.store.holds("tool", tid) if r.split("#")[0] == res)


def hold(c, res, tid="G1"):
    assert c.store.acquire([res], "game", tid) is None


def test_a_sprint_takes_the_seat_of_the_model_that_serves_it(env):
    e = env(scripts={})
    for routes, want in ((LOCAL, "gpu"), (CLAUDE, "claude"), (OTHER, "")):
        e.router.routes = routes
        e.router.__dict__.pop("_first_routes", None)
        got = e.c._session_locks(e.P, e.c.store.task("tool", "M1") or {"task_id": "M1", "project_id": "tool"})
        assert got == ([want] if want else [])


def test_the_local_model_is_shared_and_never_overfilled(env):
    e = env(at_once=3)
    e.router.routes = LOCAL
    beside(e, local_streams=1)
    e.track("one", "A1")
    e.track("two", "B1")
    e.c.approve("tool", "M1", [], "owner")
    hold(e.c, "gpu")
    for _ in range(6):
        e.c.tick()
    assert writers(e.c) == [] and not any(seat(e, t, "gpu") for t in ("M1", "A1", "B1"))
    notes = {t: e.c.store.task("tool", t)["next_action"] for t in ("M1", "A1", "B1")}
    assert "held by game/G1" in notes["M1"] and "M1 goes first" in notes["A1"]      # the tracks were queued first
    e.c.store.release("game", "G1")
    most = 0
    for _ in range(90):
        e.c.tick()
        most = max(most, len([l for l in e.c.store.locks() if l["resource"].startswith("gpu")]))
    assert most == 1 and e.row("one")["state"] == e.row("two")["state"] == "merged" and e.state("M1") == S.COMPLETE


def test_any_free_claude_seat_is_good_and_the_sum_holds(env):
    e = env(at_once=3)
    e.router.routes = CLAUDE
    beside(e, claude_agents=5)
    for r in ("claude", "claude#2", "claude#3"):
        hold(e.c, r, "G" + r[-1])
    e.P.profile.raw["resources"] = {"claude_agents": 1}        # its own number is smaller than the PC's
    e.c.tracks.refresh_track_profiles(e.P)
    t = {"task_id": "M1", "project_id": "tool"}
    assert e.c._session_locks(e.P, t) == ["claude#4"]          # not behind the game's low names
    assert e.c.store.acquire(["claude#4"], "tool", "A1") is None
    assert e.c._session_locks(e.P, t) == ["claude#4"]          # its own number is reached: it waits for its own
    e.P.profile.raw["resources"] = {}                          # no number of its own: the smallest other one
    assert e.c._session_locks(e.P, t) == ["claude#5"]
    hold(e.c, "claude#5", "G5")
    assert e.c._session_locks(e.P, t)[0] in {l["resource"] for l in e.c.store.locks()}      # five are out


def test_claude_seats_follow_the_usage_rule_of_the_game(env):
    from foundry_coordinator.tracks.resources import CLAUDE_USAGE
    e = env(at_once=3)
    e.router.routes = CLAUDE
    beside(e, claude_agents=5, claude_agents_over=2, claude_usage_pct=75.0)
    hold(e.c, "claude", "G1")
    hold(e.c, "claude#2", "G2")
    t = {"task_id": "M1", "project_id": "tool"}
    assert e.c._session_locks(e.P, t) == ["claude#3"]
    CLAUDE_USAGE["game"] = {"pct": 80.0, "ts": 0}
    try:
        assert e.c._session_locks(e.P, t)[0] in ("claude", "claude#2")       # over the line: two are out already
    finally:
        CLAUDE_USAGE.pop("game", None)


def test_a_track_waits_for_the_routers_answer_and_a_long_wait_is_told_once(env):
    e = env()
    e.router.routes = RuntimeError("HTTP 403")
    e.track("one", "A1")
    for _ in range(4):
        e.c.tick()
        e.clock.t += 1000
    assert writers(e.c) == [] and "waiting for the router" in e.c.store.task("tool", "A1")["next_action"]
    for _ in range(3):
        e.c.tick()
        e.clock.t += 1000
    told = e.alerts("waits for")
    assert len(told) == 1 and "the router's answer" in told[0]["title"]
    e.c.approve("tool", "M1", [], "owner")                     # the main sprint starts as it always did
    assert e.until(lambda: e.state("M1") == S.COMPLETE)
    e.router.routes = OTHER
    e.router.__dict__.pop("_first_routes", None)
    assert e.merged("one") and not (e.c.store.task("tool", "A1")["data"] or {}).get("seat_wait")


def test_the_last_answer_is_used_while_the_router_gives_none(env, monkeypatch):
    e = env()
    e.router.routes = LOCAL
    now = [100.0]
    monkeypatch.setattr(plain.time, "monotonic", lambda: now[0])
    assert plain.serves(e.P, "M1") == "local"
    e.router.routes = RuntimeError("HTTP 500")
    now[0] += plain.KEEP_S + 1
    assert plain.serves(e.P, "M1") == "local"
    e.router.routes = CLAUDE
    now[0] += plain.ASK_AGAIN_S + 1
    assert plain.serves(e.P, "M1") == "claude"


def test_a_usage_stop_passes_the_sprint_on_with_the_seat_of_the_next_model(env):
    from foundry_coordinator import usage_hold
    e = env()
    e.router.routes = CLAUDE
    e.router.stop = {"hold": False, "next": {"model": "local-model", "local": True}}
    usage_hold._KEPT.clear()
    try:
        e.track("one", "A1")
        t = e.c.store.task("tool", "A1")
        locks = e.c._session_locks(e.c.tracks.project_for(e.P, t), t)
        assert "gpu" in locks and "claude" not in locks
        e.router.stop = {}
        usage_hold._KEPT.clear()
        assert "claude" in e.c._session_locks(e.c.tracks.project_for(e.P, t), t)
    finally:
        usage_hold._KEPT.clear()


# ------------------------------------------------------------------------ the folder afterwards

def leftover(e, files=(), limit=400):
    """A track that is done, with `files` in its folder before it merges."""
    e.track("one", "A1")
    assert e.until(lambda: e.state("A1") == S.COMPLETE)
    wt = e.row("one")["worktree"]
    for rel in files:
        p = os.path.join(wt, *rel.split("/"))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write("x")
    assert e.merged("one")
    return wt


def test_what_can_be_made_again_goes_with_the_folder(env):
    e = env()
    wt = leftover(e, ["src/__pycache__/a.pyc", ".venv/lib/x.py", "build/out.bin", "opencode.jsonc"])
    assert e.folder_gone("one") and not os.path.exists(wt)
    assert wt not in git(e.root, "worktree", "list")


def test_an_ignored_file_that_cannot_be_made_again_keeps_the_folder(env):
    import time
    e = env()
    wt = leftover(e, [".env"])
    for _ in range(300):
        e.c.tick()
        e.clock.t += 4000
        if e.row("one")["data"].get("folder_stays"):
            break
        time.sleep(0.02)
    d = e.row("one")["data"]
    assert ".env" in d["folder_stays"] and os.path.isfile(os.path.join(wt, ".env")) and not d.get("after")
    said = [x["detail"] for x in e.c.store.events("tool", 500) if x["kind"] == "track_folder_not_removed"]
    assert len(said) == 1 and said[0]["digest"] is True and ".env" in said[0]["text"]
    assert e.row("one")["state"] == "merged"


def test_links_out_of_the_folder(tmp_path):
    here, out = tmp_path / "wt", tmp_path / "out"
    (here / ".venv" / "bin").mkdir(parents=True)
    out.mkdir()
    (out / "python3").write_text("x")
    try:
        os.symlink(out / "python3", here / ".venv" / "bin" / "python3")
    except OSError:
        pytest.skip("this account may not make links")
    assert folders.walk(str(here), True) == 0
    with pytest.raises(folders.Stay):
        folders.walk(str(here))                                # a game's folder: as before
    os.symlink(out, here / "node_modules", target_is_directory=True)
    with pytest.raises(folders.Stay, match="node_modules"):
        folders.walk(str(here), True)


# ------------------------------------------------------------------------- what the agent reads

def test_the_agent_is_told_where_it_works_and_nothing_of_studio(env):
    e = env()
    e.track("one", "A1")
    assert e.merged("one")
    said = [str(x) for s in e.P.client.sessions.values() for x in s.get("prompts") or [s]]
    text = "\n".join(said)
    assert "This sprint runs beside others" in text and e.row("one")["worktree"] in text.replace("\\\\", "\\")
    for word in ("Studio", "studio.lock", "Lune", "Rojo", "Roblox", "playtest"):
        assert word not in text, word


def test_a_reported_blocker_about_a_gate_is_heard(env):
    def stuck(ctx):
        return {"final": '```coordinator-report\n{"status": "BLOCKED", "summary": "no", "blocker": '
                         '"the studio gate cannot run", "blocker_kind": "tooling"}\n```'}
    e = env(scripts={"A1": stuck})
    e.track("one", "A1")
    for _ in range(12):
        e.c.tick()
    assert not [x for x in e.c.store.events("tool", 300) if x["kind"] == "track_studio_blocker_ignored"]


def test_the_status_says_what_kind_it_is(env):
    e = env(at_once=3)
    st = e.c.tracks.status(e.P)
    assert st["plain"] is True and st["sprints_at_once"] == 3


def test_a_game_takes_none_of_this(tmp_path, monkeypatch):
    """The steps of a game's track are the ones they were: its merge, its seats and its folder."""
    for name in ("land", "pick_unit", "serves", "no_answer", "settle_landing", "finish", "undo_rebase",
                 "failed", "refuse", "blocked", "brief"):
        monkeypatch.setattr(plain, name, lambda *a, _n=name, **k: pytest.fail(f"a game came to {_n}"))
    calls = []
    real = MERGE._git
    monkeypatch.setattr(MERGE, "_git", lambda cwd, *a, **k: (calls.append(a), real(cwd, *a, **k))[1])
    root, _ = make_repo(tmp_path, "game", TASKS)
    path = write_profile(tmp_path, "game", root, publish="none", review=False, extra="[automation]\nmax_agents = 2\n")
    c = coordinator(tmp_path, [path], {"game": by_task({"A1": write_ok("src/a1.txt")})}, clock=Clock(), max_writers=None)
    P = c.projects["game"]
    c.tracks.create(P, "one", ["A1"])
    c.tracks.start(P, "one", "owner")
    assert run_until(c, lambda: c.store.track("game", "one")["state"] == "merged", 60)
    row = c.store.track("game", "one")
    assert calls == [("merge-base", "--is-ancestor", "refs/heads/main", "HEAD"), ("rev-parse", "HEAD"),
                     ("rev-parse", "--abbrev-ref", "HEAD"), ("rev-parse", "refs/heads/track/one"),
                     ("merge", "--ff-only", "--no-overwrite-ignore", "refs/heads/track/one")]
    assert row["data"]["worktree_removed"] is True and not os.path.exists(row["worktree"])
    assert not {"after", "landing", "folder_stays"} & set(row["data"])
    st = c.tracks.status(P)
    assert not {"plain", "sprints_at_once"} & set(st)
