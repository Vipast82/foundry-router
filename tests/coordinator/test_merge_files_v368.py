"""v0.181.368: the merge gate read its files from a list cut at 400 names, or from an empty one
when git could not say or the coordinator stopped after the fast-forward. "No code files changed"
then passed a track whose code nobody had gated. A list that cannot be read never passes."""

import os

import pytest

from foundry_coordinator.adapters.git import GitError
from foundry_coordinator.projects.roblox import studio_gate as SG
from foundry_coordinator.tracks import merge as M
from tests.coordinator.helpers import by_task, git, run_until, write_ok
from tests.coordinator.test_tracks_merge import env, events, finish_track


@pytest.fixture()
def gated(monkeypatch):
    """What each merge gate was asked to check."""
    seen = []
    real = M.MergeManager._gate

    def gate(self, P, row):
        try:
            seen.append(list(self._merged_files(P, row)))
        except Exception as e:                                    # noqa: BLE001
            seen.append(e)
        return real(self, P, row)
    monkeypatch.setattr(M.MergeManager, "_gate", gate)
    return seen


def test_a_code_file_past_the_first_400_is_gated(tmp_path, gated):
    """The page keeps 400 names and the true number; the gate has them all."""
    c, P, clock, root = env(tmp_path, {"game": by_task({"B1": write_ok("art/b.txt")})})
    finish_track(c, P, "blender", ["B1"])
    # more work on the branch before it merges, as a big evidence sprint leaves it
    row = c.store.track("game", "blender")
    wt = row["worktree"]
    assert row["state"] != "merged"
    os.makedirs(os.path.join(wt, "art", "ev"), exist_ok=True)
    for i in range(450):
        with open(os.path.join(wt, "art", "ev", f"c{i:04d}.txt"), "w") as f:
            f.write("x")
    with open(os.path.join(wt, "zz_Main.server.lua"), "w") as f:
        f.write("return 1\n")
    git(wt, "add", "-A")
    git(wt, "commit", "-q", "-m", "B1: evidence and code")
    assert run_until(c, lambda: c.store.track("game", "blender")["state"] in ("merged", "failed"),
                     limit=12)
    row = c.store.track("game", "blender")
    assert gated and "zz_Main.server.lua" in gated[-1] and len(gated[-1]) == 452
    assert len(row["data"]["merged_files"]) <= 400 and row["data"]["merged_total"] == 452


def test_git_that_cannot_say_is_a_fault_not_a_pass(tmp_path, monkeypatch):
    c, P, clock, root = env(tmp_path)
    finish_track(c, P, "blender", ["B1"])

    def bad(*a, **k):
        raise GitError("git timed out")
    monkeypatch.setattr(P.ws, "changed_files", bad)
    for _ in range(4):
        c.tick()
    row = c.store.track("game", "blender")
    assert row["state"] != "merged" and (row["data"].get("gate") or {}).get("result") != "PASS"
    monkeypatch.undo()                                           # git answers again
    clock.t += 7200
    assert run_until(c, lambda: c.store.track("game", "blender")["state"] == "merged", limit=12)
    assert c.store.track("game", "blender")["data"]["merged_files"] == ["art/b.txt"]


def test_a_stop_right_after_the_fast_forward_keeps_the_files(tmp_path, gated, monkeypatch):
    """main has moved, the stage was not written: the next start used to see base == head."""
    c, P, clock, root = env(tmp_path)
    finish_track(c, P, "blender", ["B1"])
    real = M._git

    def git_(cwd, *a, **k):
        out = real(cwd, *a, **k)
        if a[:2] == ("merge", "--ff-only"):
            raise KeyboardInterrupt("the coordinator stops here")
        return out
    with monkeypatch.context() as mp:
        mp.setattr(M, "_git", git_)
        with pytest.raises(KeyboardInterrupt):
            for _ in range(8):
                c.tick()
    assert c.store.track("game", "blender")["data"]["merge_stage"] == "ff"
    assert os.path.isfile(os.path.join(root, "art", "b.txt"))    # main has moved
    assert run_until(c, lambda: c.store.track("game", "blender")["state"] == "merged", limit=10)
    assert c.store.track("game", "blender")["data"]["merged_files"] == ["art/b.txt"]
    assert gated and all(x == ["art/b.txt"] for x in gated)


def test_a_fast_forward_that_did_not_happen_is_not_on_record(tmp_path, gated, monkeypatch):
    """main moved under it: the branch is rebased, and the commits it would have brought are
    gone. Their record made every later gate check main's own files as this track's."""
    c, P, clock, root = env(tmp_path)
    finish_track(c, P, "blender", ["B1"])
    real, failed = M._git, []

    def git_(cwd, *a, **k):
        if a[:2] == ("merge", "--ff-only") and not failed:
            failed.append(1)
            with open(os.path.join(root, "zz_Main.server.lua"), "w") as f:
                f.write("return 1\n")
            git(root, "add", "-A")
            git(root, "commit", "-q", "-m", "docs: main moved")
        return real(cwd, *a, **k)
    monkeypatch.setattr(M, "_git", git_)
    assert run_until(c, lambda: events(c, "track_ff_retry"), limit=8)
    assert not c.store.track("game", "blender")["data"].get("ff_spans")
    assert run_until(c, lambda: c.store.track("game", "blender")["state"] == "merged", limit=12)
    assert c.store.track("game", "blender")["data"]["merged_files"] == ["art/b.txt"]
    assert gated and all(x == ["art/b.txt"] for x in gated)


def test_the_gates_command_never_carries_a_list_too_long_for_windows(tmp_path):
    """Every caller of the runner: a track's merge, a fast-lane sprint, scripted calls."""
    c, P, clock, root = env(tmp_path)
    many = [f"src/shared/Some/Longer/Folder/Module{i:05d}.lua" for i in range(3000)]
    odd = ["src/a,b.lua", "@x.lua", "src/c.lua"]
    fl = c.fast_lane
    for run, files in (("r1", many), ("r2", odd)):
        cmd = fl._command(P, "B1", files, run)
        assert sum(len(x) + 3 for x in cmd) < 32000
        arg = cmd[cmd.index("--files") + 1]
        assert arg.startswith("@") and SG.files_arg(arg) == files
    cmd = fl._command(P, "B1", ["src/a.lua", "src/b.lua"], "r3")
    assert cmd[cmd.index("--files") + 1] == "src/a.lua,src/b.lua"        # as before
    with pytest.raises(OSError):
        fl._command(P, "B1", ["src/a\nb.lua"], "r4")


def test_a_merge_without_a_record_does_not_pass(tmp_path):
    """No spans and no base of its sprints: the gate's list cannot be read."""
    c, P, clock, root = env(tmp_path)
    finish_track(c, P, "blender", ["B1"])
    assert run_until(c, lambda: c.store.track("game", "blender")["state"] == "merged", limit=6)
    row = c.store.track("game", "blender")
    m = next(v for v in vars(c.tracks).values() if isinstance(v, M.MergeManager))
    assert m._merged_files(P, row) == ["art/b.txt"]
    row["data"].pop("ff_spans", None)
    row["data"].pop("merge_base", None)
    c.store.x("UPDATE tasks SET data='{}', base_sha=''")
    with pytest.raises(GitError):
        m._merged_files(P, row)
    assert events(c, "track_merged")


def test_the_gate_reads_a_long_list_from_a_file(tmp_path):
    p = tmp_path / "merge_files.txt"
    names = [f"docs/{i:04d}.md" for i in range(3000)] + ["src/server/Main.lua"]
    p.write_text("\n".join(names) + "\n", encoding="utf-8")
    assert SG.files_arg("@" + str(p)) == names
    assert SG.files_arg("a.lua, b.lua") == ["a.lua", "b.lua"]
    with pytest.raises(OSError):
        SG.files_arg("@" + str(tmp_path / "gone.txt"))
