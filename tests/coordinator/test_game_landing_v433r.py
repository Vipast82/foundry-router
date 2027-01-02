"""v0.181.433, tracks/landing.py for a game: a track's landing on main is whole or not there, a file git ignores is never written
over, and the main checkout's sprint does not stand behind one of a track for the local model."""
import os
import subprocess

import pytest

import foundry_platform as _plat
from foundry_coordinator import prep_queue as PQ
from foundry_coordinator import states as S
from foundry_coordinator.adapters.base import FAIL, VerificationResult
from foundry_coordinator.tracks import candidate as CD
from foundry_coordinator.tracks import landing as L
from foundry_coordinator.tracks import merge as M
from tests.coordinator.helpers import by_task, coordinator, git, make_repo, run_until, write_ok, write_profile
from tests.coordinator.test_tracks_merge import Clock, events, finish_track

FILES = {"docs/keep.md": "old\n", "docs/old.md": "going\n", "docs/held.md": "OK old\n", ".gitignore": "*.local\n"}
NEW = {"docs/keep.md": "new", "docs/made/b.md": "OK", "docs/held.md": "OK new"}
TASKS = [{"id": "T1", "title": "main", "spec": "Write src/a.txt.", "scope": ["src/a.txt"]},
         {"id": "B1", "title": "beside", "spec": "Write docs.", "scope": ["docs/", "src/b.txt", "src/his.local"]},
         {"id": "C1", "title": "beside too", "spec": "Write docs/c.md.", "scope": ["docs/c.md"]},
         *[{"id": f"M{i}", "title": "main too", "spec": f"Write docs/m{i}.md.", "scope": [f"docs/m{i}.md"]}
           for i in range(3)]]
DONE = '```coordinator-report\n{"status": "DONE", "summary": "did it"}\n```'


class Game:
    """One game with a finished track. `first`: merge_test_first; documents alone are not tested in the checkout,
    so both ways land with the same git step."""

    def __init__(self, tmp, first, writes=NEW, more="", ignore=True):
        self.tmp, self.clock = tmp, Clock()
        self.root, _ = make_repo(tmp, "game", TASKS)
        for name, text in {**FILES, **({} if ignore else {".gitignore": "*.tmp\n"})}.items():
            self.put(name, text)
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "files")
        self.prof = write_profile(tmp, "game", self.root, publish="none", review=False, extra=(
            f"[automation]\nmax_agents = 3\nmerge_test_first = {'true' if first else 'false'}\n{more}"))
        self.scripts = {"game": by_task({
            "T1": write_ok("src/a.txt"), "C1": write_ok("docs/c.md"),
            **{f"M{i}": write_ok(f"docs/m{i}.md") for i in range(3)},
            "B1": lambda ctx: {"writes": dict(writes), "commit": "B1: work", "final": DONE}})}
        self.engine()

    def engine(self):
        self.c = coordinator(self.tmp, [self.prof], self.scripts, clock=self.clock, max_writers=None)
        self.P = self.c.projects["game"]
        self.P.adapter.closeout_mode = lambda: "session"           # a sprint ends with a session that closes it
        return self

    def go(self, n=1, step=21):
        for _ in range(n):
            self.c.tick()
            self.clock.t += step
        return self

    def state(self, tid):
        return self.c.store.task("game", tid)["state"]

    def put(self, name, text):
        p = os.path.join(self.root, *name.split("/"))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)

    def read(self, name):
        p = os.path.join(self.root, *name.split("/"))
        return open(p, encoding="utf-8").read().strip() if os.path.exists(p) else None

    def row(self, name="two"):
        return self.c.store.track("game", name)

    def done(self, name="two", sprints=("B1",)):
        """Its sprint is finished; its merge has not moved main."""
        self.c.tracks.create(self.P, name, list(sprints))
        self.c.tracks.start(self.P, name, "o")
        assert run_until(self.c, lambda: all(self.c.store.task("game", s)["state"] == S.COMPLETE for s in sprints),
                         limit=80)
        return self

    def merged(self, name="two", limit=20):
        for _ in range(limit):
            if self.row(name)["state"] == "merged":
                return True
            self.c.tick()
            self.clock.t += 61
        return self.row(name)["state"] == "merged"

    def main(self):
        return git(self.root, "rev-parse", "refs/heads/main")

    def as_it_was(self):
        return (self.read("docs/keep.md"), self.read("docs/held.md"), self.read("docs/made/b.md")) == (
            "old", "OK old", None) and not os.path.exists(os.path.join(self.root, "docs", "made")) \
            and git(self.root, "status", "--porcelain") == ""

    def told(self, word):
        return [e["detail"]["text"] for e in events(self.c, "operator_notice") if word in str(e["detail"])]


def half(m, err="", stop=False, held="docs/held.md"):
    """git as it ends when a program holds `held`: the track's other files are written, main is not moved."""
    real = M._git

    def git_(cwd, *a, **k):
        if a[:2] != ("merge", "--ff-only"):
            return real(cwd, *a, **k)
        for p, _, new in L._changes(cwd, "HEAD", a[-1]):
            full = os.path.join(cwd, *p.split("/"))
            if p != held:
                os.makedirs(os.path.dirname(full), exist_ok=True)
                with open(full, "w", encoding="utf-8", newline="") as f:
                    f.write(L._run(cwd, "cat-file", "blob", new).stdout)
        if stop:
            raise KeyboardInterrupt
        out = real(cwd, "rev-parse", "--verify", "-q", "no-such-thing", check=False)
        out.stderr = err
        return out
    m.setattr(M, "_git", git_)
    m.setattr(CD, "_git", git_)


def stopped(g, monkeypatch):
    """The coordinator ends while git moves the files; the next one starts."""
    with monkeypatch.context() as m:
        half(m, stop=True)
        with pytest.raises(KeyboardInterrupt):
            for _ in range(20):
                g.c.tick()
    assert g.row()["data"]["landing"] and not g.as_it_was()
    return g


both = pytest.mark.parametrize("first", [False, True])


@both
def test_a_landing_leaves_nothing_on_record(tmp_path, first):
    g = Game(tmp_path, first).done()
    assert g.merged() and g.read("docs/keep.md") == "new" and git(g.root, "status", "--porcelain") == ""
    assert not {"landing", "land_again", "ff_blocked"} & set(g.row()["data"])
    assert events(g.c, "track_landing_settled") == [] and events(g.c, "operator_notice") == []


@both
def test_a_held_file_leaves_the_checkout_as_it_was(tmp_path, monkeypatch, first):
    g = Game(tmp_path, first).done()
    before, tries = g.main(), []
    with monkeypatch.context() as m:
        half(m, "error: unable to unlink old 'docs/held.md': Invalid argument\n")
        for _ in range(40):
            g.c.tick()
            g.clock.t += 20
            assert g.as_it_was() and not g.row()["data"].get("landing")
            tries.append(len(events(g.c, "track_landing_settled")))
        assert g.main() == before and "docs/held.md" in g.row()["data"]["merge_wait"]
        assert 2 <= tries[-1] <= 15                               # once a minute, not on every look
        assert len(g.told("cannot merge")) == 1 and "uncommitted" not in str(g.told("cannot merge"))
    assert g.merged() and g.read("docs/held.md") == "OK new" and git(g.root, "status", "--porcelain") == ""


@both
def test_a_stop_in_the_middle_is_made_good_at_the_next_start(tmp_path, monkeypatch, first):
    g = Game(tmp_path, first).done()
    before = g.main()
    stopped(g, monkeypatch)
    g.put("docs/mine.md", "the owner's\n")
    assert g.c.tracks.merger.checks_busy(g.P) == "two"
    g.c.approve("game", "T1", [], "o")
    g.engine().go()
    assert g.read("docs/keep.md") == "new" and g.row()["data"]["landing"]     # the git of it may still be at work
    g.go()
    assert g.main() == before and g.read("docs/keep.md") == "old" and g.read("docs/made/b.md") is None
    assert not g.row()["data"].get("landing") and g.read("docs/mine.md") == "the owner's"
    assert len(events(g.c, "track_landing_settled")) == 1 and events(g.c, "operator_notice") == []
    assert run_until(g.c, lambda: g.state("T1") == S.COMPLETE, limit=40)
    assert g.merged() and g.read("src/a.txt").startswith("OK") and g.read("docs/mine.md") == "the owner's"


@both
def test_a_stop_after_main_moved_needs_nothing(tmp_path, monkeypatch, first):
    g = Game(tmp_path, first).done()
    real = M._git

    def git_(cwd, *a, **k):
        out = real(cwd, *a, **k)
        if a[:2] == ("merge", "--ff-only"):
            raise KeyboardInterrupt
        return out
    with monkeypatch.context() as m:
        m.setattr(M, "_git", git_)
        m.setattr(CD, "_git", git_)
        with pytest.raises(KeyboardInterrupt):
            for _ in range(20):
                g.c.tick()
    at = g.main()
    g.engine()
    assert g.merged() and g.main() == at and events(g.c, "track_landing_settled") == []
    assert not {"landing", "land_again"} & set(g.row()["data"])


@both
@pytest.mark.parametrize("what", ["unreadable", "no comparison", "no end"])
def test_a_half_landing_stays_on_record_until_it_is_known(tmp_path, monkeypatch, first, what):
    g = Game(tmp_path, first).done()
    before = g.main()
    stopped(g, monkeypatch).engine()
    g.c.tracks.create(g.P, "three", ["C1"])
    g.c.tracks.start(g.P, "three", "o")
    with monkeypatch.context() as m:
        real = L._run

        def run(cwd, *a, **k):
            if what == "no end" and a[0] == "diff":
                raise subprocess.TimeoutExpired(["git", "diff"], 600)
            out = real(cwd, *a, **k)
            if (a[0] == "diff") if what == "no comparison" else (
                    "hash-object" in a and "docs/keep.md" in k.get("data", "")):
                out.returncode, out.stdout, out.stderr = 128, "", "fatal: bad object"
            return out
        m.setattr(L, "_run", run)
        g.c.approve("game", "T1", [], "o")
        for _ in range(25):
            g.c.tick()
            g.clock.t += 61
        d = g.row()["data"]
        assert d["landing"] and g.main() == before and g.row()["state"] == "merging"
        assert {"unreadable": "docs/keep.md (it cannot be read now)", "no comparison": "bad object",
                "no end": "timed out"}[what] in d["merge_wait"]
        assert g.row("three")["data"]["merge_wait"] == "the landing of track two is made good first"
        assert not g.c.store.task("game", "T1").get("session_id")      # nobody works on a half landing
        assert len(g.told("cannot merge")) == 1
    assert g.merged(limit=60) and g.merged("three", 60) and git(g.root, "status", "--porcelain") == ""


@both
def test_a_stopped_tracks_landing_is_made_good_too(tmp_path, monkeypatch, first):
    g = Game(tmp_path, first).done()
    stopped(g, monkeypatch).engine()
    g.c.store.update_track("game", "two", state="stopped")
    g.go(2)
    assert g.as_it_was() and not g.row()["data"].get("landing")


@both
def test_a_file_git_ignores_is_named_and_not_written_over(tmp_path, first):
    g = Game(tmp_path, first, writes={"docs/made.md": "OK", "docs/his.local": "OK from the track"})
    g.done()
    before = g.main()
    g.put("docs/his.local", "his own")
    wt = g.row()["worktree"]
    if g.row()["state"] != "merged":                              # an ignored file is committed on purpose
        git(wt, "add", "-f", "docs/his.local")
        if git(wt, "status", "--porcelain"):
            git(wt, "commit", "-q", "-m", "B1: its file")
    for _ in range(16):
        g.c.tick()
        g.clock.t += 61
    why = g.row()["data"]["merge_wait"]
    assert g.main() == before and g.read("docs/his.local") == "his own"
    assert "docs/his.local stands there" in why and "once it is moved" in why and not g.row()["data"].get("landing")
    assert len(g.told("cannot merge")) == 1 and events(g.c, "track_landing_settled") == []
    os.remove(os.path.join(g.root, "docs", "his.local"))
    assert g.merged() and g.read("docs/his.local") == "OK from the track"


def test_a_file_git_ignores_stays_when_the_merge_is_tested_first(tmp_path):
    """Code is tested in the main checkout: the candidate is checked out there before main moves."""
    g = Game(tmp_path, True, writes={"src/b.txt": "OK", "src/his.local": "OK from the track"})
    g.done()
    wt = g.row()["worktree"]
    git(wt, "add", "-f", "src/his.local")
    if git(wt, "status", "--porcelain"):
        git(wt, "commit", "-q", "-m", "B1: its file")
    g.put("src/his.local", "his own")
    for _ in range(6):
        g.c.tick()
        g.clock.t += 61
    assert g.read("src/his.local") == "his own" and "src/his.local stands there" in g.row()["data"]["merge_wait"]
    os.remove(os.path.join(g.root, "src", "his.local"))
    assert g.merged() and g.read("src/his.local") == "OK from the track"


@both
def test_a_record_an_older_release_left_alone_is_taken_up_again(tmp_path, monkeypatch, first):
    """That release does not read it. Main has the track meanwhile, or it has other work."""
    g = Game(tmp_path, first).done()
    stopped(g, monkeypatch)
    git(g.root, "checkout", "-q", "--", ".")
    os.remove(os.path.join(g.root, "docs", "made", "b.md"))
    git(g.root, "merge", "-q", "--ff-only", "refs/heads/track/two")
    at = g.main()
    g.engine()
    g.c.tick()
    assert g.main() == at and not g.row()["data"].get("landing") and g.read("docs/keep.md") == "new"
    assert events(g.c, "track_landing_settled") == [] and g.merged()


@both
@pytest.mark.parametrize("at", [S.APPROVED, S.CLOSING])
def test_a_main_sprint_that_goes_on_meanwhile_and_the_record_both_get_on(tmp_path, monkeypatch, first, at):
    """It was paused when the landing began. It is refused its start while the record is open."""
    g = Game(tmp_path, first)
    g.c.approve("game", "T1", [], "o")
    real = g.c._acquire
    with monkeypatch.context() as m:
        m.setattr(g.c, "_acquire", lambda P, t, *a, **k: {"resource": "x"} if g.state("T1") in (
            S.APPROVED, S.CLOSING) and t["task_id"] == "T1" else real(P, t, *a, **k))
        assert run_until(g.c, lambda: g.state("T1") in (S.APPROVED, S.CLOSING), limit=30)
        g.c.pause("game", "T1", "a look")
    g.c.store.update_task("game", "T1", resume_state=at)
    g.done()
    stopped(g, monkeypatch).engine()
    g.c.resume("game", "T1")
    assert g.state("T1") == at
    since = g.clock.t
    g.go(6)
    assert float(g.row()["data"].get("merge_wait_since") or since) >= since     # its time of waiting began anew
    assert not g.row()["data"].get("landing") and len(events(g.c, "track_landing_settled")) == 1
    assert run_until(g.c, lambda: g.state("T1") == S.COMPLETE, limit=40)
    assert g.merged() and git(g.root, "status", "--porcelain") == "" and g.read("docs/held.md") == "OK new"


@both
def test_a_main_sprint_is_checked_when_the_landing_is_made_good(tmp_path, monkeypatch, first):
    """It was paused before its checks and is resumed while the record is open."""
    g = Game(tmp_path, first)
    g.c.approve("game", "T1", [], "o")
    with monkeypatch.context() as m:
        m.setattr(g.c, "_verifying", lambda P, t: None)
        assert run_until(g.c, lambda: g.state("T1") == S.VERIFYING, limit=30)
        g.c.pause("game", "T1", "a look")
    g.done()
    stopped(g, monkeypatch).engine()
    g.c.resume("game", "T1")
    main, seen, real = g.main(), [], g.P.adapter.verify
    g.P.adapter.verify = lambda *a, **k: seen.append((g.read("docs/keep.md"), g.row()["data"].get("landing"))) or real(
        *a, **k)
    g.go()
    assert g.state("T1") == S.VERIFYING and g.row()["data"]["landing"] and g.main() == main and seen == []
    assert "merge gate of track two" in g.c.store.task("game", "T1")["next_action"]
    g.go(4)
    assert run_until(g.c, lambda: g.state("T1") == S.COMPLETE, limit=40)
    assert seen and seen[0] == ("old", None) and len(events(g.c, "track_landing_settled")) == 1
    assert g.merged() and git(g.root, "status", "--porcelain") == "" and g.read("docs/held.md") == "OK new"


def test_a_main_sprint_at_work_is_waited_for_and_the_owner_is_told_once(tmp_path, monkeypatch):
    g = Game(tmp_path, False).done()
    stopped(g, monkeypatch).engine()
    g.c.approve("game", "T1", [], "o")
    g.c.store.update_task("game", "T1", state=S.REVIEWING, next_action="review")
    for state in (S.REVIEWING, S.VERIFYING, S.IMPLEMENTING) * 3:
        g.c.store.update_task("game", "T1", state=state, next_action="session working")
        L.tick(g.c.tracks.merger, g.P)
        g.clock.t += 200
    assert g.row()["data"]["landing"] and not g.as_it_was()
    told = [x for x in g.told("cannot merge") if "track two" in x]
    assert len(told) == 1 and "main sprint busy: T1" in told[0]
    # refused its start, but its session still runs a turn: it is at work
    g.c.store.update_task("game", "T1", state=S.IMPLEMENTING, session_id="s1",
                          next_action="waiting for the merge gate of track two (its checks run in the main checkout)")
    with monkeypatch.context() as m:
        m.setattr(PQ, "_session_busy", lambda *a: True)
        assert L._quiet(g.c.tracks.merger, g.P, "two")[0] is False
    with monkeypatch.context() as m:
        m.setattr(PQ, "_session_busy", lambda *a: False)
        assert L._quiet(g.c.tracks.merger, g.P, "two")[0] is True
        assert L._quiet(g.c.tracks.merger, g.P, "twofold")[0] is False
        g.c.store.update_task("game", "T1", next_action="waiting for track three's merge to land first (landing drain)")
        assert L._quiet(g.c.tracks.merger, g.P, "two")[0] is True


@both
def test_nothing_is_touched_while_git_is_still_at_work(tmp_path, monkeypatch, first):
    """The coordinator was stopped alone: the git it started holds its lock, goes on, and ends."""
    g = Game(tmp_path, first).done()
    stopped(g, monkeypatch)
    lock = os.path.join(g.root, ".git", "index.lock")
    open(lock, "w").close()
    g.engine().go(12, 100)
    assert g.row()["data"]["landing"] and g.read("docs/keep.md") == "new" and g.read("docs/made/b.md") == "OK"
    told = g.told("cannot merge")
    assert len(told) == 1 and "may still be at work" in told[0] and f"delete {lock}" in told[0]
    os.remove(lock)
    g.go(1, 5)
    assert g.read("docs/made/b.md") == "OK"                        # the lock went a moment ago: main moves now
    git(g.root, "read-tree", "--reset", "-u", "refs/heads/track/two")
    git(g.root, "update-ref", "refs/heads/main", "refs/heads/track/two")
    at = g.main()
    g.go(1)
    assert not g.row()["data"].get("landing") and git(g.root, "status", "--porcelain") == ""
    assert events(g.c, "track_landing_settled") == [] and g.merged() and g.main() == at
    assert g.read("docs/made/b.md") == "OK"


def test_put_back_touches_nothing_when_git_holds_its_lock(tmp_path, monkeypatch):
    g = Game(tmp_path, False).done()
    stopped(g, monkeypatch)
    rec = dict(g.row()["data"]["landing"])
    lock = os.path.join(g.root, ".git", "index.lock")
    open(lock, "w").close()
    assert lock in L.put_back(g.P, rec) and g.read("docs/made/b.md") == "OK"
    os.remove(lock)
    with monkeypatch.context() as m:                              # a git that starts just after that look
        real = L._run

        def run(cwd, *a, **k):
            if "rm" in a:
                open(lock, "w").close()
            return real(cwd, *a, **k)
        m.setattr(L, "_run", run)
        assert "index.lock" in L.put_back(g.P, rec)
    assert g.read("docs/made/b.md") == "OK" and g.read("docs/keep.md") == "new"
    os.remove(lock)
    assert L.put_back(g.P, rec) == "" and g.as_it_was()


@pytest.mark.parametrize("mine", ["", "the owner's"])
def test_a_folder_that_became_a_file_comes_back(tmp_path, mine):
    """What the track brought goes before main's files come back; a file that is neither's stays."""
    g = Game(tmp_path, False)
    g.put("docs/part/one.md", "one\n")
    git(g.root, "add", "-A")
    git(g.root, "commit", "-q", "-m", "a folder")
    base = g.main()
    git(g.root, "checkout", "-q", "-b", "other")
    git(g.root, "rm", "-rq", "docs/part")
    g.put("docs/part", "a file now\n")
    git(g.root, "add", "-A")
    git(g.root, "commit", "-q", "-m", "other")
    rec = {"base": base, "tip": git(g.root, "rev-parse", "HEAD"), "dirs": [], "there": []}
    git(g.root, "symbolic-ref", "HEAD", "refs/heads/main")          # the files of the track, and main has not moved
    if mine:
        g.put("docs/part", mine)
        L.put_back(g.P, rec)
        assert rec["odd"] == ["docs/part", "docs/part/one.md"] and g.read("docs/part") == mine
        return
    assert L.put_back(g.P, rec) == "" and rec["odd"] == []
    assert g.read("docs/part/one.md") == "one" and git(g.root, "status", "--porcelain") == ""


def test_an_edit_made_while_the_files_are_put_back_stays(tmp_path, monkeypatch):
    g = Game(tmp_path, False).done()
    stopped(g, monkeypatch)
    rec = dict(g.row()["data"]["landing"])
    with monkeypatch.context() as m:
        real = L._run

        def run(cwd, *a, **k):
            if "rm" in a:                                         # every file was looked at by now
                g.put("docs/keep.md", "his edit\n")
                g.put("docs/made/b.md", "his too\n")
            return real(cwd, *a, **k)
        m.setattr(L, "_run", run)
        assert L.put_back(g.P, rec) == ""
    assert g.read("docs/keep.md") == "his edit" and g.read("docs/made/b.md") == "his too"
    assert sorted(rec["odd"]) == ["docs/keep.md", "docs/made/b.md"] and rec["moved"] == 0


def test_a_record_that_cannot_be_read_stops_nothing_else(tmp_path):
    g = Game(tmp_path, False).done()
    g.c.store.merge_track_data("game", "two", landing={"ts": 1.0})
    L.tick(g.c.tracks.merger, g.P)
    assert g.row()["data"]["landing"] == {"ts": 1.0}


def test_a_record_whose_commit_is_gone_says_how_it_ends(tmp_path, monkeypatch):
    g = Game(tmp_path, False).done()
    stopped(g, monkeypatch).engine()
    g.c.store.merge_track_data("game", "two", landing={**g.row()["data"]["landing"], "tip": "1" * 40})
    g.go(14, 100)
    told = g.told("cannot merge")
    assert g.row()["data"]["landing"] and len(told) == 1 and "ends by itself once no file" in told[0]
    git(g.root, "checkout", "-q", "--", ".")
    g.go(1)
    assert not g.row()["data"].get("landing")


def with_ignored(tmp_path, first, text, more="", known=True):
    """A finished track that brings a file git ignores (not `known`: one git does not ignore); the main checkout has
    one of that name."""
    g = Game(tmp_path, first, writes={"src/b.txt": "OK", "src/his.local": "OK from the track"},
             more="landing_drain_minutes = 5\n" + more, ignore=known).done()
    wt = g.row()["worktree"]
    git(wt, "add", "-f", "src/his.local")
    if git(wt, "status", "--porcelain"):
        git(wt, "commit", "-q", "-m", "B1: its file")
    with open(os.path.join(wt, "src", "his.local"), "rb") as f:
        same = f.read()
    g.put("src/his.local", "")
    with open(os.path.join(g.root, "src", "his.local"), "wb") as f:
        f.write(same if text is None else text)
    return g


@both
def test_an_ignored_file_in_the_way_stops_that_track_only(tmp_path, first):
    g = with_ignored(tmp_path, first, b"OK his own")
    g.go(20, 61)
    assert "src/his.local stands there" in g.row()["data"]["merge_wait"]
    g.c.approve("game", "T1", [], "o")
    for _ in range(40):
        g.go(1, 61)
    assert g.state("T1") == S.COMPLETE and g.row()["state"] == "merging" and g.read("src/his.local") == "OK his own"


def one_after_the_other(g, move=lambda: None):
    """Five main sprints that follow each other at once; `move()` while the second is at work. How many had ended
    when the track was merged; none of them was at work at that moment."""
    todo = ["T1", "C1", "M0", "M1", "M2"]
    for tid in todo:
        if not g.c.store.task("game", tid):
            g.c.approve("game", tid, [], "o")
    for _ in range(200):
        if g.state("C1") == S.IMPLEMENTING:
            move()
        g.go(1, 61)
        if g.row()["state"] == "merged":
            return sum(g.state(t) == S.COMPLETE for t in todo)
        if not all(g.state(t) == S.COMPLETE for t in todo):
            continue
        return 99
    raise AssertionError([(t, g.state(t), g.c.store.task("game", t)["next_action"]) for t in todo] + [g.row()["data"]])


def quiet_when_it_lands(g, monkeypatch):
    """Notes what main sprints were at work each time the track's work came into the main checkout."""
    at, real = [], L.keeping
    monkeypatch.setattr(L, "keeping", lambda P, *a: at.append(g.c.tracks.main_quiescent(P)[1]) or real(P, *a))
    return at


@both
@pytest.mark.parametrize("window", [False, True])
@pytest.mark.parametrize("known", [True, False])
def test_once_the_file_is_moved_the_merge_has_its_turn_at_the_next_gap(tmp_path, monkeypatch, first, window, known):
    g = with_ignored(tmp_path, first, b"OK his own", "merge_window = true\nmerge_window_minutes = 1\n" if window else "",
                     known)
    g.go(20, 61)
    assert g.row()["data"]["ff_names"] == ["src/his.local"] and g.row()["data"]["ff_blocked"]
    his = os.path.join(g.root, "src", "his.local")

    def move():
        if os.path.exists(his) and g.row()["state"] == "merging":
            os.replace(his, str(tmp_path / "his.local"))
    at = quiet_when_it_lands(g, monkeypatch)
    got = one_after_the_other(g, move)
    # tested first and with the merge window on, the new test of it waits for that window: one sprint later
    assert got <= 2 + (first and window) and at and not any(at)
    assert g.read("src/his.local") == "OK from the track" and g.row()["data"].get("ff_names") is None


@both
def test_a_landing_that_was_taken_back_has_its_turn_at_the_next_gap(tmp_path, monkeypatch, first):
    g = stopped(Game(tmp_path, first, more="landing_drain_minutes = 5\n").done(), monkeypatch).engine()
    g.c.approve("game", "T1", [], "o")
    g.go(3, 21)
    assert "landing" not in {k for k, v in g.row()["data"].items() if v} and g.row()["data"]["ff_names"] == []
    at = quiet_when_it_lands(g, monkeypatch)
    assert one_after_the_other(g) < 5 and at and not any(at)


@pytest.mark.parametrize("tested", ["afterwards", "first, documents", "first, code"])
def test_a_merge_that_a_held_file_stopped_has_its_turn_once_main_moved_on(tmp_path, monkeypatch, tested):
    more, real = "landing_drain_minutes = 5\n", (M._git, CD._git)
    g = with_code(tmp_path, more) if "code" in tested else Game(tmp_path, tested != "afterwards", more=more).done()
    if "code" in tested:
        holds(monkeypatch, "docs/held.md", err="error: unable to unlink old 'docs/held.md'")
    else:
        half(monkeypatch, "error: unable to unlink old 'docs/held.md'")
    g.go(12, 61)
    assert "unable to unlink" in g.row()["data"]["merge_wait"] and g.as_it_was()

    def closed():
        monkeypatch.setattr(M, "_git", real[0])
        monkeypatch.setattr(CD, "_git", real[1])
    at = quiet_when_it_lands(g, monkeypatch)
    assert one_after_the_other(g, closed) <= 3 and at and not any(at)
    assert g.read("docs/held.md") == "OK new" and g.row()["data"].get("ff_names") is None


@both
def test_a_file_that_is_missing_after_a_stop_is_named(tmp_path, monkeypatch, first):
    g = stopped(Game(tmp_path, first).done(), monkeypatch).engine()
    os.remove(os.path.join(g.root, "docs", "keep.md"))             # git takes a file away before it writes the new one
    g.go(4)
    told = [x for x in g.told("neither as on") if "docs/keep.md (it is missing)" in x]
    assert len(told) == 1 and "`git checkout -- <file>` brings them back" in told[0]
    git(g.root, "checkout", "--", "docs/keep.md")
    assert g.merged() and g.read("docs/keep.md") == "new"


@both
def test_an_ignored_file_with_the_same_bytes_is_not_in_the_way(tmp_path, first):
    g = with_ignored(tmp_path, first, None)
    assert g.merged() and g.read("src/his.local") == "OK from the track" and g.told("cannot merge") == []


def at_its_close(tmp_path, first, more="", waited=36):
    """A long main sprint has come to its closing session; a track's merge has waited for it for about `waited` minutes."""
    g = Game(tmp_path, first, more=more)
    g.c.approve("game", "T1", [], "o")
    g.go(2, 0)
    sess = g.P.client.sessions[g.c.store.task("game", "T1")["session_id"]]
    sess["pending"] = False                                       # its session works on
    g.done().go(waited, 60)
    assert g.row()["data"]["merge_wait"] == "main sprint busy: T1 IMPLEMENTING"
    sess["pending"] = True                                        # and ends now
    return g


@both
@pytest.mark.parametrize("more, waited", [("", 36), ("merge_window = true\n", 36), ("landing_drain_minutes = 10\n", 13)])
def test_a_closing_main_sprint_ends_and_the_merge_goes_before_the_next_one(tmp_path, first, more, waited):
    """As delivered (30 minutes), with the merge window, and with a shorter time."""
    g = at_its_close(tmp_path, first, more, waited)
    g.c.approve("game", "C1", [], "o")                            # the next main sprint
    for _ in range(40):
        g.go(1, 60)
        if g.row()["state"] != "merged":
            assert g.state("C1") in (S.QUEUED, S.READY) and not g.c.store.task("game", "C1").get("session_id")
    assert [g.state("T1"), g.state("C1"), g.row()["state"]] == [S.COMPLETE, S.COMPLETE, "merged"]
    assert g.read("docs/keep.md") == "new" and git(g.root, "status", "--porcelain") == ""


@both
def test_a_repo_change_still_goes_before_the_closing_session(tmp_path, first):
    g = at_its_close(tmp_path, first)
    PQ.ensure(g.c.store)
    old = g.clock.t - 3600
    g.c.store.x("INSERT INTO prep_queue (id, project_id, ord, kind, source, message, condition, status, created_ts, "
                "updated_ts) VALUES (?,?,?,?,?,?,?,?,?,?)",
                ("pq-test", "game", 1, "patch", "x.patch", "prep: x", "{}", "pending", old, old))
    assert g.c._landing_drain(g.P, closing=True) == "prep entry pq-test"
    notes = set()
    with pytest.MonkeyPatch.context() as m:
        m.setattr(PQ, "tick", lambda *a, **k: None)                # it has not landed yet
        for _ in range(12):
            g.go(1, 60)
            notes.add((g.state("T1"), g.c.store.task("game", "T1")["next_action"]))
    assert (S.CLOSING, "waiting for prep entry pq-test to land first (landing drain)") in notes
    assert g.state("T1") == S.CLOSING and not g.c.store.holds("game", "T1")    # the checkout is free for it
    assert PQ.safe_point(g.c, g.P)[0]
    g.c.store.x("UPDATE prep_queue SET status='landed' WHERE id='pq-test'")
    g.go(20, 60)
    assert g.state("T1") == S.COMPLETE and g.merged()


def test_a_file_where_a_folder_would_be_is_in_the_way(tmp_path):
    g = Game(tmp_path, False)
    g.put("a.local", "x\n")
    assert L._stands(g.root, "a.local/b.md") == "a.local" and L._stands(g.root, "docs/none.md") == ""
    assert L._stands(g.root, "docs/keep.md") == "docs/keep.md"


def test_the_main_sprint_and_a_tracks_wait_for_the_local_model(tmp_path):
    g = Game(tmp_path, False)
    c, P = g.c, g.P
    c.tracks.create(P, "two", ["B1"])
    c.tracks.start(P, "two", "o")
    c.approve("game", "T1", [], "o")
    c.store.x("UPDATE queue SET position=1 WHERE task_id='B1'")
    c.store.x("UPDATE queue SET position=9 WHERE task_id='T1'")
    c.store.update_task("game", "B1", state=S.READY, next_action="waiting for gpu (held by game/X)")
    c.store.update_task("game", "T1", state=S.READY, next_action="waiting for gpu (held by game/X)")
    track = c.tracks.project_for(P, c.store.task("game", "B1"))
    assert c._acquire(track, c.store.task("game", "B1"), ["gpu"])["task_id"] == "T1"
    assert c._acquire(P, c.store.task("game", "T1"), ["gpu"]) is None and c.store.holds("game", "T1") == ["gpu"]
    c.store.release("game", "T1")
    # a track that ended holds no place in this line, and two of the main checkout keep the queue's order
    c.store.update_track("game", "two", state="stopped")
    c.store.update_task("game", "T1", next_action="waiting for gpu (held by game/X)")
    assert c._acquire(P, c.store.task("game", "T1"), ["gpu"])["task_id"] == "B1"


def test_the_words_git_uses_before_it_writes():
    for s in ("error: The following untracked working tree files would be overwritten by merge:\n\ta\n",
              "error: Your local changes to the following files would be overwritten by merge:\n\ta\n",
              "fatal: Not possible to fast-forward, aborting.\n"):
        assert L._BEFORE.search(s)
    assert L.LATE_S == 900
    assert not L._BEFORE.search("error: unable to unlink old 'a': Invalid argument\n")
    assert M.LD is L


@pytest.mark.parametrize("off", [True, False])
def test_putting_files_back_runs_the_hooks_only_where_the_project_runs_them(tmp_path, monkeypatch, off):
    """[software] git_hooks = "off" holds for these git calls, too."""
    from foundry_coordinator.adapters import git as G
    from foundry_coordinator.tracks import landing
    from tests.stand_in import stand_in
    root, _ = make_repo(tmp_path, "tool", TASKS)
    hook = os.path.join(root, ".git", "hooks", "post-checkout")
    os.makedirs(os.path.dirname(hook), exist_ok=True)
    stand_in(hook, "#!/bin/sh\necho ran > hook-ran\n")
    monkeypatch.setitem(G.HOOKS_OFF, os.path.normcase(os.path.abspath(root)), lambda: off)
    name = git(root, "ls-files").splitlines()[0]
    assert landing._run(str(root), "checkout", "HEAD", "--", name).returncode == 0
    assert os.path.exists(os.path.join(root, "hook-ran")) is not off


def holds(m, *held, err="", but=None):
    """git as it goes on when a program holds `held`: these files stay as they were, and it ends well.
    `but`: not on the way to this branch."""
    real = CD._git

    def git_(cwd, *a, **k):
        if a[:2] != ("checkout", "-q") or but in a:
            return real(cwd, *a, **k)
        full, was = {p: os.path.join(cwd, *p.split("/")) for p in held}, {}
        for p, f in full.items():
            if os.path.exists(f):
                with open(f, "rb") as h:
                    was[f] = h.read()
        r = real(cwd, *a, **k)
        for f, data in was.items():
            os.makedirs(os.path.dirname(f), exist_ok=True)
            with open(f, "wb") as h:
                h.write(data)
        r.stderr = err
        return r
    m.setattr(CD, "_git", git_)


def with_code(tmp_path, more=""):
    """Tested first in the main checkout: the track brings code, a new folder and other texts, and a file goes."""
    g = Game(tmp_path, True, writes={**NEW, "src/b.txt": "OK"}, more=more).done()
    wt = g.row()["worktree"]
    git(wt, "rm", "-q", "docs/old.md")
    git(wt, "commit", "-q", "-m", "B1: it goes")
    return g


def checked(g, result=None):
    """What the checks of the merge see: [(branch, the held file, the file that goes)]."""
    seen, real = [], g.P.adapter.verify

    def verify(spec, phase, revision, base_=None):
        seen.append((git(g.root, "symbolic-ref", "--short", "HEAD"), g.read("docs/held.md"), g.read("docs/old.md")))
        return [VerificationResult("x.lint", result, True, "", "line 3", revision)] if result else real(
            spec, phase, revision, base_)
    g.P.adapter.verify = verify
    return seen


@pytest.mark.parametrize("held", ["docs/held.md", "docs/old.md"])
@pytest.mark.parametrize("err", ["", "warning: unable to unlink 'docs/it.md': Invalid argument\n"])
def test_the_merge_is_tested_only_when_every_file_is_there(tmp_path, monkeypatch, held, err):
    g = with_code(tmp_path)
    seen, before = checked(g), g.main()
    with monkeypatch.context() as m:
        holds(m, held, err=err)
        for _ in range(12):
            g.go(1, 20)
            assert g.as_it_was() and g.read("docs/old.md") == "going" and not g.row()["data"].get("landing")
            assert CD.current(g.P) == "main" and git(g.root, "branch", "--list", "merge-check/*") == ""
        assert seen == [] and g.main() == before and g.row()["state"] == "merging"
        assert ("unable to unlink 'docs/it.md'" if err else f"{held} stayed as it was") in g.row()["data"]["merge_wait"]
        assert 2 <= len(events(g.c, "track_landing_settled")) <= 5         # once a minute, not on every look
    assert g.merged() and seen and set(seen) == {("merge-check/two", "OK new", None)}
    assert git(g.root, "status", "--porcelain") == "" and g.told("the main checkout is on") == []


def test_a_held_file_that_cannot_be_put_back_at_once_is_on_record(tmp_path, monkeypatch):
    g = with_code(tmp_path)
    seen = checked(g)
    with monkeypatch.context() as m:
        holds(m, "docs/held.md")
        m.setattr(L, "put_back", lambda P, rec: "docs/keep.md (in use)")
        assert run_until(g.c, lambda: g.row()["data"].get("landing"), limit=20)
        g.c.approve("game", "T1", [], "o")
        g.go(4)
        assert "docs/keep.md (in use)" in g.row()["data"]["merge_wait"] and seen == []
        assert g.state("T1") in (S.READY, S.QUEUED) and g.told("the main checkout is on") == []
    g.engine()                                                     # also by a coordinator that starts anew
    seen = checked(g)
    g.go(1)
    assert g.as_it_was() and CD.current(g.P) == "main" and not g.row()["data"].get("landing") and seen == []
    assert run_until(g.c, lambda: g.state("T1") == S.COMPLETE, limit=40)
    assert g.merged() and g.read("docs/held.md") == "OK new" and git(g.root, "status", "--porcelain") == ""


@pytest.mark.parametrize("held", ["docs/held.md", "docs/made/b.md"])
def test_main_has_its_own_files_after_a_merge_that_failed_its_checks(tmp_path, monkeypatch, held):
    g = with_code(tmp_path)
    seen, before = checked(g, FAIL), g.main()
    with monkeypatch.context() as m:
        holds(m, held, but="merge-check/two")
        assert run_until(g.c, lambda: g.row()["state"] == "failed", limit=20)
    g.go(3)
    assert seen and g.main() == before and CD.current(g.P) == "main" and g.as_it_was()
    assert g.read("docs/old.md") == "going" and not g.row()["data"].get("landing")
    assert git(g.root, "branch", "--list", "merge-check/*") == "" and g.told("the main checkout is on") == []


@pytest.mark.parametrize("held", [(), ("docs/held.md",)])
def test_a_submodule_that_the_track_raises_is_no_held_file(tmp_path, monkeypatch, held):
    """git leaves the submodule's folder as it is. A file beside it that a program holds is found as ever."""
    g = Game(tmp_path, True, writes={**NEW, "src/b.txt": "OK"})
    g.put("vendor/lib/a.txt", "one\n")
    lib = os.path.join(g.root, "vendor", "lib")
    git(lib, "init", "-q")
    for k, v in (("user.name", "t"), ("user.email", "t@example.com")):
        git(lib, "config", k, v)
    git(lib, "add", "-A")
    git(lib, "commit", "-q", "-m", "one")
    one = git(lib, "rev-parse", "HEAD")
    git(lib, "commit", "-q", "--allow-empty", "-m", "two")
    two = git(lib, "rev-parse", "HEAD")
    git(lib, "checkout", "-q", one)
    git(g.root, "update-index", "--add", "--cacheinfo", f"160000,{one},vendor/lib")
    git(g.root, "commit", "-q", "-m", "a submodule")
    assert git(g.root, "status", "--porcelain") == ""
    wt = g.done().row()["worktree"]
    git(wt, "update-index", "--cacheinfo", f"160000,{two},vendor/lib")
    git(wt, "commit", "-q", "-m", "B1: the submodule's next commit")
    seen = checked(g)
    with monkeypatch.context() as m:
        holds(m, *held)
        g.go(6, 61)
        if held:
            assert g.as_it_was() and seen == [] and "docs/held.md stayed as it was" in g.row()["data"]["merge_wait"]
    assert g.merged() and seen and {x[:2] for x in seen} == {("merge-check/two", "OK new")}
    assert git(g.root, "rev-parse", "HEAD:vendor/lib") == two and git(lib, "rev-parse", "HEAD") == one
    assert g.told("neither as on") == [] and g.told("cannot merge") == []


@pytest.mark.skipif(not _plat.is_windows(), reason="only Windows keeps an open file from being replaced")
def test_a_file_that_a_program_has_open(tmp_path):
    g = with_code(tmp_path)
    seen = checked(g)
    with open(os.path.join(g.root, "docs", "held.md"), encoding="utf-8"), \
            open(os.path.join(g.root, "docs", "old.md"), encoding="utf-8"):
        g.go(6, 61)
        assert g.as_it_was() and g.read("docs/old.md") == "going" and seen == []
        assert "unable to unlink" in g.row()["data"]["merge_wait"]
    assert g.merged() and set(seen) == {("merge-check/two", "OK new", None)}
