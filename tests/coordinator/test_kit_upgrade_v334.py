"""v0.181.334: `python -m foundry_coordinator kit status|upgrade` (Roblox game factory plan phase 6,
section 4 "Kit version").

A small kit lives in its own git repo (so the older kit file can be found in its history). A game
is seeded from kit v1.0.0 with the real seed code (render + lock_doc), then the kit moves to
v1.1.0. `kit upgrade` must take the files the game never edited, leave the edited ones to a
sprint with the kit's own change, never touch the working tree or HEAD, and queue the branch only
in the project whose main checkout it read."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from foundry_coordinator import kit_upgrade as KU
from foundry_coordinator import newgame as NG


def git(cwd, *args, check=True):
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True,
                          encoding="utf-8", check=check).stdout.strip()


def _write(root: Path, files: dict):
    for rel, text in files.items():
        p = root / rel
        if text is None:
            if p.exists():
                p.unlink()
            continue
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(text.encode("utf-8") if isinstance(text, str) else text)


MANIFEST = """[kit]
name = "roblox"
version = "{v}"

[files]
rojo_only = ["tools/rojo_serve.ps1"]
asset_pack = ["tools/blender/a.py"]
verbatim = ["tools/hooks/pre-commit"]
"""

V1 = {
    "docs/A.md": "# {{GAME_NAME}}\nkit line one\n",                    # unedited, kit changes
    "docs/B.md": "line 1\nline 2\nline 3\nline 4\nline 5\n",           # edited, kit changes
    "docs/D.md": "dropped by the kit\n",                               # unedited, kit drops
    "docs/E.md": "dropped, but the game edited it\n",                  # edited, kit drops
    "docs/F.md": "the game deletes this\n",                            # deleted, kit changes
    "docs/G.md": "never changes\n",
    "docs/SPRINTS.md": "# sprints\n",
    "docs/MASTER_ORDER.md": "| ID | Track | What | Why |\n|---|---|---|---|\n",
    "tools/hooks/pre-commit": "#!/bin/sh\necho {{GAME_NAME}}\n",
    "tools/rojo_serve.ps1": "rojo only\n",
    "tools/blender/a.py": "asset pack\n",
    "src/v.lua": "local V = '{{KIT_VERSION}}'\n\n\nreturn V\n",
}


@pytest.fixture()
def kit(tmp_path):
    """(kit_dir, root): the kit at v1.0.0, committed in its own repo."""
    root = tmp_path / "foundry"
    kd = root / "kits" / "roblox"
    _write(kd, {"kit.toml": MANIFEST.format(v="1.0.0")})
    _write(kd / "template", V1)
    git(root.parent, "init", "-q", str(root))
    git(root, "add", "-A")
    git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "kit 1.0.0")
    return kd, root


def seed(tmp_path, kd, studio_sync="mcp_push", assets=False):
    g = tmp_path / "game"
    g.mkdir()
    git(g, "init", "-q", "-b", "main")
    values = NG.token_values(project_id="crash", name="Crash", repo_name="Crash", env_prefix="CR",
                             studio_sync=studio_sync, version=NG.kit_version(kd))
    hashes = NG.render(g, values, studio_sync=studio_sync, assets=assets, kit_dir=kd)
    lock = NG.lock_doc(values, {"studio_sync": studio_sync, "assets": assets,
                                "rojo_fallback": False, "client": "opencode"}, hashes, kd)
    _write(g, {NG.LOCK_REL: json.dumps(lock, indent=1) + "\n"})
    git(g, "add", "-A")
    git(g, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "kit: initial")
    return g


def game_edits(g):
    _write(g, {"docs/B.md": "line 1\nline 2 (the game's edit)\nline 3\nline 4\nline 5\n",
               "docs/E.md": "dropped, and the game changed it\n", "docs/F.md": None})
    git(g, "add", "-A")
    git(g, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "game edits")


def kit_v11(kd, root):
    _write(kd, {"kit.toml": MANIFEST.format(v="1.1.0")})
    _write(kd / "template", {
        "docs/A.md": "# {{GAME_NAME}}\nkit line one, better\n",
        "docs/B.md": "line 1\nline 2\nline 3\nline 4 (kit fix)\nline 5\n",
        "docs/C.md": "a new kit file for {{GAME_NAME}}\n",
        "docs/D.md": None, "docs/E.md": None,
        "docs/F.md": "the kit changed F\n",
        "tools/hooks/pre-commit": "#!/bin/sh\necho {{GAME_NAME}} v2\n",
    })
    git(root, "add", "-A")
    git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "kit 1.1.0")


def args(g, kd, cmd="upgrade", **kw):
    return SimpleNamespace(kitcmd=cmd, repo=str(g), kit_dir=str(kd), queue="", by="t", **kw)


def show(g, rev, rel):
    r = subprocess.run(["git", "show", f"{rev}:{rel}"], cwd=str(g), capture_output=True)
    return r.stdout.decode("utf-8") if r.returncode == 0 else None


def run(a):
    lines = []
    code = KU.run(a, out=lines.append)
    return code, "\n".join(lines)


# --------------------------------------------------------------------------- the upgrade

def test_an_upgrade_takes_unedited_files_and_sends_edited_ones_to_a_sprint(tmp_path, kit):
    kd, root = kit
    g = seed(tmp_path, kd)
    game_edits(g)
    kit_v11(kd, root)
    head = git(g, "rev-parse", "HEAD")
    tree_before = git(g, "status", "--porcelain")
    code, out = run(args(g, kd))
    assert code == 0, out
    branch = next(l.split()[2] for l in out.splitlines() if l.startswith("KIT BRANCH"))
    assert branch.startswith("kit/upgrade-1.1.0-")
    # HEAD, the working tree and the checked-out branch are untouched
    assert git(g, "rev-parse", "HEAD") == head and git(g, "status", "--porcelain") == tree_before
    assert git(g, "symbolic-ref", "--short", "HEAD") == "main"
    assert git(g, "rev-parse", f"{branch}^") == head
    # taken: changed and new kit files, the version token, the hook (verbatim, mode kept)
    assert show(g, branch, "docs/A.md") == "# Crash\nkit line one, better\n"
    assert show(g, branch, "docs/C.md") == "a new kit file for Crash\n"
    assert show(g, branch, "src/v.lua") == "local V = '1.1.0'\n\n\nreturn V\n"
    assert show(g, branch, "tools/hooks/pre-commit") == "#!/bin/sh\necho {{GAME_NAME}} v2\n"
    # deleted: dropped by the kit and never edited
    assert show(g, branch, "docs/D.md") is None
    # left alone: the game's own edits and its deletion
    assert "the game's edit" in show(g, branch, "docs/B.md")
    assert show(g, branch, "docs/E.md") == "dropped, and the game changed it\n"
    assert show(g, branch, "docs/F.md") is None
    # out of the seed's options: never added
    assert show(g, branch, "tools/rojo_serve.ps1") is None
    assert show(g, branch, "tools/blender/a.py") is None
    # the sprint: a block, a row, and the kit's own change for B
    sprints = show(g, branch, "docs/SPRINTS.md")
    assert "### KIT-1.1.0 — Kit upgrade v1.0.0 -> v1.1.0" in sprints
    assert "`docs/B.md`" in sprints and "`docs/E.md`" in sprints
    assert "| KIT-1.1.0 | main | NOT STARTED — kit upgrade v1.0.0 -> v1.1.0" in show(
        g, branch, "docs/MASTER_ORDER.md")
    notes = show(g, branch, "docs/progress/KIT-1.1.0_UPGRADE.md")
    assert "-line 4\n+line 4 (kit fix)" in notes              # from the older kit file
    assert "line 2 (the game's edit)" not in notes            # the kit's change only
    assert "no longer ships this file" in notes               # E
    # the lock: new version, taken hashes, edited files pending, deleted ones gone
    lock = json.loads(show(g, branch, NG.LOCK_REL))
    old = json.loads(show(g, head, NG.LOCK_REL))
    assert lock["version"] == "1.1.0" and lock["upgrades"][-1]["branch"] == branch
    assert lock["files"]["docs/A.md"] == KU.sha(b"# Crash\nkit line one, better\n")
    assert lock["files"]["docs/B.md"] == old["files"]["docs/B.md"]       # the merge base
    assert lock["pending"]["docs/B.md"] == KU.sha(
        b"line 1\nline 2\nline 3\nline 4 (kit fix)\nline 5\n")
    for gone in ("docs/D.md", "docs/E.md"):
        assert gone not in lock["files"] and gone not in lock["pending"]
    # the game's deletion is remembered, so a later kit change never brings F back
    assert lock["files"]["docs/F.md"] == old["files"]["docs/F.md"]
    assert "docs/F.md" not in lock["pending"]
    for line in ("TAKE    docs/A.md", "TAKE    docs/C.md (new)", "DELETE  docs/D.md",
                 "SPRINT  docs/B.md (changed)", "SPRINT  docs/E.md (dropped)",
                 "LEFT    docs/F.md (the game deleted it)"):
        assert line in out


def test_the_hook_keeps_its_executable_mode(tmp_path, kit):
    kd, root = kit
    g = seed(tmp_path, kd)
    git(g, "update-index", "--chmod=+x", "tools/hooks/pre-commit")
    git(g, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "x")
    kit_v11(kd, root)
    code, out = run(args(g, kd))
    branch = next(l.split()[2] for l in out.splitlines() if l.startswith("KIT BRANCH"))
    assert git(g, "ls-tree", branch, "tools/hooks/pre-commit").startswith("100755")


def test_no_upgrade_starts_from_a_merge_that_is_being_tested(tmp_path, kit):
    kd, root = kit
    g = seed(tmp_path, kd)
    kit_v11(kd, root)
    git(g, "checkout", "-q", "-b", "merge-check/art")
    code, out = run(args(g, kd))
    assert code == 2 and "merge of track art is being tested" in out and "KIT BRANCH" not in out


def test_no_edits_means_no_sprint(tmp_path, kit):
    kd, root = kit
    g = seed(tmp_path, kd)
    kit_v11(kd, root)
    code, out = run(args(g, kd))
    branch = next(l.split()[2] for l in out.splitlines() if l.startswith("KIT BRANCH"))
    assert show(g, branch, "docs/SPRINTS.md") == "# sprints\n"
    assert show(g, branch, "docs/progress/KIT-1.1.0_UPGRADE.md") is None
    assert json.loads(show(g, branch, NG.LOCK_REL))["pending"] == {}
    assert show(g, branch, "docs/B.md") == "line 1\nline 2\nline 3\nline 4 (kit fix)\nline 5\n"


def test_status_writes_nothing_and_an_up_to_date_game_needs_nothing(tmp_path, kit):
    kd, root = kit
    g = seed(tmp_path, kd)
    refs = git(g, "for-each-ref")
    code, out = run(args(g, kd, cmd="upgrade"))
    assert code == 0 and "KIT UP TO DATE" in out and git(g, "for-each-ref") == refs
    kit_v11(kd, root)
    code, out = run(args(g, kd, cmd="status"))
    assert code == 0 and "kit v1.0.0 -> v1.1.0" in out and git(g, "for-each-ref") == refs


def test_an_upgrade_never_goes_back_and_needs_a_lock(tmp_path, kit):
    kd, root = kit
    g = seed(tmp_path, kd)
    lock = json.loads((g / NG.LOCK_REL).read_text(encoding="utf-8"))
    lock["version"] = "2.0.0"
    _write(g, {NG.LOCK_REL: json.dumps(lock)})
    git(g, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "x")
    code, out = run(args(g, kd))
    assert code == 2 and "upgrade Foundry first" in out
    git(g, "rm", "-q", NG.LOCK_REL)
    git(g, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "y")
    code, out = run(args(g, kd))
    assert code == 2 and "not seeded from the kit" in out


@pytest.mark.parametrize("bad", [{"files": {"../x": "0" * 64}},
                                 {"files": {"a": "nothex"}},
                                 {"options": {"studio_sync": "ftp"}},
                                 {"version": "latest"}, {"pending": []}])
def test_a_bad_lock_is_refused(tmp_path, kit, bad):
    kd, root = kit
    g = seed(tmp_path, kd)
    lock = json.loads((g / NG.LOCK_REL).read_text(encoding="utf-8"))
    lock.update(bad)
    _write(g, {NG.LOCK_REL: json.dumps(lock)})
    git(g, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "x")
    code, out = run(args(g, kd))
    assert code == 2 and "KIT NOT DONE" in out


def test_a_new_token_the_lock_has_no_value_for_stops_it(tmp_path, kit):
    kd, root = kit
    g = seed(tmp_path, kd)
    _write(kd, {"kit.toml": MANIFEST.format(v="1.2.0")})
    _write(kd / "template", {"docs/A.md": "{{NEW_THING}}\n"})
    code, out = run(args(g, kd))
    assert code == 2 and "NEW_THING" in out and "newer Foundry" in out


def test_a_crlf_render_still_counts_as_unedited(tmp_path, kit):
    """A Foundry checkout with autocrlf rendered CRLF; the game committed LF."""
    kd, root = kit
    g = seed(tmp_path, kd)
    lock = json.loads((g / NG.LOCK_REL).read_text(encoding="utf-8"))
    lock["files"]["docs/A.md"] = KU.sha(b"# Crash\r\nkit line one\r\n")
    _write(g, {NG.LOCK_REL: json.dumps(lock)})
    git(g, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "x")
    kit_v11(kd, root)
    code, out = run(args(g, kd))
    assert "TAKE    docs/A.md" in out


def test_without_history_the_notes_give_the_whole_new_file(tmp_path, kit, monkeypatch):
    kd, root = kit
    g = seed(tmp_path, kd)
    game_edits(g)
    kit_v11(kd, root)
    monkeypatch.setattr(KU, "find_base", lambda *a, **k: (None, ""))
    code, out = run(args(g, kd))
    branch = next(l.split()[2] for l in out.splitlines() if l.startswith("KIT BRANCH"))
    notes = show(g, branch, "docs/progress/KIT-1.1.0_UPGRADE.md")
    assert "older kit file is not known" in notes and "line 4 (kit fix)" in notes


def test_a_second_upgrade_diffs_from_the_pending_files_base_and_adds_no_second_row(tmp_path,
                                                                                     kit):
    kd, root = kit
    g = seed(tmp_path, kd)
    game_edits(g)
    kit_v11(kd, root)
    code, out = run(args(g, kd))
    branch = next(l.split()[2] for l in out.splitlines() if l.startswith("KIT BRANCH"))
    git(g, "merge", "-q", "--ff-only", branch)
    # the sprint has not run yet; a second run (same kit) only reports the pending file
    code, out = run(args(g, kd, cmd="status"))
    assert "PENDING 1 file(s)" in out and "SPRINT  docs/B.md (changed)" in out
    refs = git(g, "for-each-ref")
    code, out = run(args(g, kd))
    assert code == 0 and "KIT UP TO DATE" in out and "1 file(s) wait for sprint KIT-1.1.0" in out
    assert git(g, "for-each-ref") == refs
    # a later kit changes B again: the sprint row is not added twice, and the diff starts at
    # the base the lock still holds (the sprint never ran)
    _write(kd, {"kit.toml": MANIFEST.format(v="1.1.1")})
    _write(kd / "template", {"docs/B.md": "line 1\nline 2\nline 3\nline 4 (kit fix)\nline 5!\n",
                             "docs/F.md": "F changes again\n"})
    git(root, "add", "-A")
    git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "kit 1.1.1")
    code, out = run(args(g, kd))
    b2 = next(l.split()[2] for l in out.splitlines() if l.startswith("KIT BRANCH"))
    assert show(g, b2, "docs/MASTER_ORDER.md").count("| KIT-1.1.0 |") == 1
    assert show(g, b2, "docs/MASTER_ORDER.md").count("| KIT-1.1.1 |") == 1
    notes = show(g, b2, "docs/progress/KIT-1.1.1_UPGRADE.md")
    assert "-line 4\n" in notes and "+line 5!" in notes
    assert show(g, b2, "docs/F.md") is None                    # the game's deletion holds
    assert "LEFT    docs/F.md" in out


def test_the_seed_still_renders_byte_for_byte(tmp_path, kit):
    kd, _ = kit
    g = seed(tmp_path, kd, studio_sync="rojo", assets=True)
    assert (g / "tools/hooks/pre-commit").read_text(encoding="utf-8") == \
        "#!/bin/sh\necho {{GAME_NAME}}\n"                       # verbatim: no tokens
    assert (g / "docs/A.md").read_text(encoding="utf-8") == "# Crash\nkit line one\n"
    assert (g / "tools/rojo_serve.ps1").exists() and (g / "tools/blender/a.py").exists()
    with pytest.raises(NG.SeedError, match="already exists"):
        NG.render(g, NG.token_values(project_id="crash", name="Crash", repo_name="Crash",
                                     env_prefix="CR", studio_sync="rojo", version="1.0.0"),
                  studio_sync="rojo", assets=True, kit_dir=kd)


def test_the_real_kit_seeds_a_game_that_is_up_to_date(tmp_path):
    """The shipped kit: a game seeded from it now needs nothing from kit upgrade."""
    g = seed(tmp_path, NG.KIT_DIR, assets=True)
    p = KU.plan(str(g), NG.KIT_DIR)
    files = NG.render_files(p["values"], studio_sync="mcp_push", assets=True)
    assert p["unchanged"] == len(files) and KU.changes(p) == 0 and not p["edited"]
    assert NG.LOCK_REL not in files and "tools/rojo_serve.ps1" not in files
    assert (NG.KIT_DIR / "KIT_VERSION").read_text(encoding="utf-8").strip() == \
        NG.kit_version() == "1.7.2"
    assert (NG.KIT_DIR / "template" / "docs" / "runbooks" / "KIT_UPGRADE.md").is_file()


CACHES = {"tools/__pycache__/lock.cpython-312.pyc": "x", "tools/hooks/__pycache__/note.txt": "x",
          "tools/old.pyc": "x", "tools/old.pyo": "x"}


def test_what_python_leaves_beside_a_kit_tool_is_no_kit_file(tmp_path, kit):
    """A tool of the kit that was run or imported leaves cache files in the template."""
    kd, root = kit
    before = KU.plan(str(seed(tmp_path, kd)), kd)
    _write(kd / "template", CACHES)
    (tmp_path / "second").mkdir()
    g = seed(tmp_path / "second", kd)
    assert not [p for p in g.rglob("*") if NG.is_cache(p.relative_to(g))]
    lock = json.loads((g / NG.LOCK_REL).read_text(encoding="utf-8"))
    assert not set(CACHES) & set(lock["files"]) and "tools/hooks/pre-commit" in lock["files"]
    p = KU.plan(str(g), kd)
    assert KU.changes(p) == 0 and p["unchanged"] == before["unchanged"] > 0
    assert not any(KU.kit_shipped(rel, kd) for rel in CACHES) and KU.kit_shipped("docs/A.md", kd)
    # a game that was given one earlier: an upgrade takes none along and deletes none
    lock["files"]["tools/old.pyc"] = KU.sha(b"x")
    _write(g, {NG.LOCK_REL: json.dumps(lock), "tools/old.pyc": "x"})
    git(g, "add", "-A", "-f")
    git(g, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "an older seed")
    p = KU.plan(str(g), kd)
    assert p["ignored"] == ["tools/old.pyc"] and not p["delete"] and not p["take"]


# --------------------------------------------------------------------------- the CLI

def test_the_cli_runs_without_a_coordinator(tmp_path, kit, capsys):
    from foundry_coordinator.cli import main as cli_main
    kd, root = kit
    g = seed(tmp_path, kd)
    kit_v11(kd, root)
    code = cli_main(["--state", str(tmp_path / "nostate"), "kit", "upgrade", "--repo", str(g),
                     "--kit-dir", str(kd)])
    out = capsys.readouterr().out
    assert code == 0 and "KIT BRANCH kit/upgrade-1.1.0-" in out and "prep add" in out
    assert not (tmp_path / "nostate").exists()                  # no coordinator state opened


def test_queue_adds_a_branch_repo_change_only_for_the_projects_own_checkout(tmp_path, kit,
                                                                            monkeypatch):
    from foundry_coordinator import cli
    kd, root = kit
    g = seed(tmp_path, kd)
    kit_v11(kd, root)
    added = []

    class P:
        profile = SimpleNamespace(workspace=str(g))

    c = SimpleNamespace(projects={"crash": P(), "other": SimpleNamespace(
        profile=SimpleNamespace(workspace=str(tmp_path)))})
    from foundry_coordinator import prep_queue
    monkeypatch.setattr(prep_queue, "add", lambda c_, pid, kind, msg, **kw: added.append(
        (pid, kind, msg, kw["source"])) or {"id": "pq-1"})
    a = SimpleNamespace(kitcmd="upgrade", repo=str(g), kit_dir=str(kd), queue="other", by="t")
    assert cli._kit_queue_cmd(c, a) == 2 and not added
    assert git(g, "for-each-ref", "refs/heads/kit") == ""          # nothing made for it
    a.queue = "crash"
    assert cli._kit_queue_cmd(c, a) == 0
    assert added[0][:3] == ("crash", "branch", "kit: upgrade v1.0.0 -> v1.1.0")
    assert added[0][3].startswith("kit/upgrade-1.1.0-")
    assert ("kit", "upgrade") in cli._WRITING


def test_the_upgrade_branch_lands_through_the_prep_queue_patch(tmp_path, kit):
    """The prep queue lands a branch as the diff of its own commits: it applies on a HEAD
    that moved on in other files."""
    kd, root = kit
    g = seed(tmp_path, kd)
    game_edits(g)
    kit_v11(kd, root)
    code, out = run(args(g, kd))
    branch = next(l.split()[2] for l in out.splitlines() if l.startswith("KIT BRANCH"))
    _write(g, {"src/other.lua": "return 1\n"})
    git(g, "add", "-A")
    git(g, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "later work")
    from foundry_coordinator import prep_queue
    p = tmp_path / "k.patch"
    d = prep_queue._branch_own_diff(str(g), branch, str(p))
    assert d.returncode == 0 and p.read_bytes().strip()
    git(g, "apply", "--index", "--check", str(p))


def test_docs_and_release_notes_name_the_command():
    root = Path(__file__).resolve().parents[2]
    kitdoc = (root / "docs" / "ROBLOX_KIT.md").read_text(encoding="utf-8")
    assert "kit upgrade" in kitdoc and "kit status" in kitdoc
    notes = (root / "docs" / "RELEASE_NOTES.md").read_text(encoding="utf-8")
    assert "## v0.181.334" in notes


# --------------------------------------------------------------------------- review fixes

def _branch(out):
    return next(l.split()[2] for l in out.splitlines() if l.startswith("KIT BRANCH"))


def _commit_all(g, msg="x"):
    git(g, "add", "-A")
    git(g, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", msg)


def _relock(g, **changes):
    lock = json.loads((g / NG.LOCK_REL).read_text(encoding="utf-8"))
    for k, v in changes.items():
        if callable(v):
            v(lock)
        else:
            lock[k] = v
    _write(g, {NG.LOCK_REL: json.dumps(lock, indent=1)})
    _commit_all(g)


def test_a_version_only_kit_change_is_merged_into_an_edited_file(tmp_path, kit):
    kd, root = kit
    g = seed(tmp_path, kd)
    _write(g, {"src/v.lua": "local V = '1.0.0'\n\n\nreturn V -- the game's note\n"})
    _commit_all(g)
    kit_v11(kd, root)
    code, out = run(args(g, kd))
    b = _branch(out)
    assert "MERGED  src/v.lua" in out and "SPRINT  src/v.lua" not in out
    assert show(g, b, "src/v.lua") == "local V = '1.1.0'\n\n\nreturn V -- the game's note\n"
    lock = json.loads(show(g, b, NG.LOCK_REL))
    assert lock["files"]["src/v.lua"] == KU.sha(b"local V = '1.1.0'\n\n\nreturn V\n")
    assert "src/v.lua" not in lock["pending"]


def test_a_version_line_the_game_rewrote_goes_to_the_sprint(tmp_path, kit):
    kd, root = kit
    g = seed(tmp_path, kd)
    _write(g, {"src/v.lua": "local V = 'mine'\n\n\nreturn V\n"})
    _commit_all(g)
    kit_v11(kd, root)
    code, out = run(args(g, kd))
    assert "SPRINT  src/v.lua (changed)" in out
    notes = show(g, _branch(out), "docs/progress/KIT-1.1.0_UPGRADE.md")
    assert "-local V = '1.0.0'\n+local V = '1.1.0'" in notes  # the base found at v1.0.0
    assert "Hash when done: `" + KU.sha(b"local V = '1.1.0'\n\n\nreturn V\n") + "`" in notes


def test_a_lock_never_deletes_a_file_the_kit_never_shipped(tmp_path, kit):
    kd, root = kit
    g = seed(tmp_path, kd)
    _write(g, {".github/workflows/ci.yml": "on: push\n", "tests/place_instances.json": "{}\n"})
    _commit_all(g)
    _relock(g, files=lambda l: l["files"].update({
        ".github/workflows/ci.yml": KU.sha(b"on: push\n"),
        "tests/place_instances.json": KU.sha(b"{}\n")}))
    kit_v11(kd, root)
    code, out = run(args(g, kd))
    b = _branch(out)
    assert show(g, b, ".github/workflows/ci.yml") == "on: push\n"
    assert show(g, b, "tests/place_instances.json") == "{}\n"
    assert "IGNORED .github/workflows/ci.yml" in out and "DELETE  .github" not in out


@pytest.mark.parametrize("rel", ["a\n100755 " + "0" * 40 + "\tsrc/x", '"quoted"', "a\tb",
                                 "docs/../x", ".GIT/config", "a\\b"])
def test_a_lock_path_that_could_inject_an_index_line_is_refused(tmp_path, kit, rel):
    kd, root = kit
    g = seed(tmp_path, kd)
    _relock(g, files=lambda l: l["files"].update({rel: "0" * 64}))
    code, out = run(args(g, kd))
    assert code == 2 and "bad file entry" in out


@pytest.mark.parametrize("change,why", [
    (lambda l: l["values"].update(GAME_NAME='Cr"ash'), "quote"),
    (lambda l: l["values"].update(TEST_PLACE_ID="12x"), "number"),
    (lambda l: l["values"].update(ROJO_PORT="80; rm"), "number"),
    (lambda l: l["values"].update(ENV_PREFIX="cr"), "not allowed"),
    (lambda l: l.update(kit="other"), "not 'roblox'"),
])
def test_lock_values_are_checked_as_the_seed_checks_them(tmp_path, kit, change, why):
    kd, root = kit
    g = seed(tmp_path, kd)
    _relock(g, x=change)
    kit_v11(kd, root)
    code, out = run(args(g, kd))
    assert code == 2 and why in out


def test_note_drop_and_added_decisions(tmp_path, kit):
    kd, root = kit
    g = seed(tmp_path, kd)
    # the game already wrote the new A; it removed D (the kit drops it too); it has its own C
    _write(g, {"docs/A.md": "# Crash\nkit line one, better\n", "docs/D.md": None,
               "docs/C.md": "the game's own C\n"})
    _commit_all(g)
    kit_v11(kd, root)
    code, out = run(args(g, kd))
    b = _branch(out)
    lock = json.loads(show(g, b, NG.LOCK_REL))
    assert lock["files"]["docs/A.md"] == KU.sha(b"# Crash\nkit line one, better\n")   # note
    assert "docs/D.md" not in lock["files"]                                             # drop
    assert "SPRINT  docs/C.md (added)" in out and show(g, b, "docs/C.md") == "the game's own C\n"
    assert lock["pending"]["docs/C.md"] == KU.sha(b"a new kit file for Crash\n")


def test_a_kit_that_goes_back_clears_the_pending_entry(tmp_path, kit):
    kd, root = kit
    g = seed(tmp_path, kd)
    game_edits(g)
    kit_v11(kd, root)
    code, out = run(args(g, kd))
    git(g, "merge", "-q", "--ff-only", _branch(out))
    _write(kd, {"kit.toml": MANIFEST.format(v="1.1.1")})
    _write(kd / "template", {"docs/B.md": V1["docs/B.md"]})      # the kit undoes its fix
    git(root, "add", "-A")
    git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "kit 1.1.1")
    code, out = run(args(g, kd))
    lock = json.loads(show(g, _branch(out), NG.LOCK_REL))
    assert "docs/B.md" not in lock["pending"] and "SPRINT  docs/B.md" not in out
    assert show(g, _branch(out), "docs/progress/KIT-1.1.1_UPGRADE.md") is None


def test_a_game_back_at_the_base_while_pending_takes_the_kit_file(tmp_path, kit):
    kd, root = kit
    g = seed(tmp_path, kd)
    game_edits(g)
    kit_v11(kd, root)
    code, out = run(args(g, kd))
    git(g, "merge", "-q", "--ff-only", _branch(out))
    _write(g, {"docs/B.md": V1["docs/B.md"]})                   # the game undoes its edit
    _commit_all(g)
    code, out = run(args(g, kd))
    b = _branch(out)
    assert "TAKE    docs/B.md" in out
    assert "docs/B.md" not in json.loads(show(g, b, NG.LOCK_REL))["pending"]


def test_the_order_row_goes_inside_the_order_table(tmp_path, kit):
    kd, root = kit
    g = seed(tmp_path, kd)
    _write(g, {"docs/MASTER_ORDER.md": "# Order\n\n## 2. Order\n\n| ID | Track | What | Why |\n"
                                       "|---|---|---|---|\n| S1 | main | DONE — x | y |\n\n"
                                       "## 3. Notes\n\nlater text\n"})
    _commit_all(g)
    game_edits(g)
    kit_v11(kd, root)
    code, out = run(args(g, kd))
    mo = show(g, _branch(out), "docs/MASTER_ORDER.md")
    assert mo.index("| KIT-1.1.0 |") < mo.index("## 3. Notes")
    assert "| S1 | main | DONE — x | y |\n| KIT-1.1.0 | main |" in mo
    assert mo.endswith("later text\n")


def test_a_bold_sprint_id_counts_as_present_and_a_longer_id_does_not():
    assert KU._has_sprint(b"| **KIT-1.1.0** | main |", "KIT-1.1.0")
    assert not KU._has_sprint(b"| KIT-1.1.0.1 | main |", "KIT-1.1.0")
    assert KU._has_sprint(b"### KIT-1.1.0 \xe2\x80\x94 x", "KIT-1.1.0")
    assert not KU._has_sprint(b"### KIT-1.1.0.1 x", "KIT-1.1.0")


def test_the_append_keeps_the_bytes_before_it():
    raw = b"# s\n\xff\xfe odd bytes\n"
    assert KU._append(raw, "x\n") == raw + b"x\n"


def test_a_long_diff_is_cut_and_its_fence_closes():
    t = KU._fence(("```\n" + "a\n" * 40000).encode(), "diff")
    assert t.startswith("````diff\n") and "\n````\n\n(cut: the rest is in the kit)" in t


def test_a_second_unlanded_branch_is_named_and_a_subfolder_is_refused(tmp_path, kit):
    kd, root = kit
    g = seed(tmp_path, kd)
    kit_v11(kd, root)
    code, out = run(args(g, kd))
    first = _branch(out)
    code, out = run(args(g, kd))
    assert f"NOTE    an earlier upgrade branch {first} has not landed" in out
    code, out = run(args(g / "docs", kd))
    assert code == 2 and "not the top folder" in out


def test_without_kit_history_nothing_is_deleted(tmp_path, kit, monkeypatch):
    kd, root = kit
    g = seed(tmp_path, kd)
    kit_v11(kd, root)
    monkeypatch.setattr(KU, "kit_root", lambda kit_dir=None: None)
    code, out = run(args(g, kd))
    assert "IGNORED docs/D.md" in out and show(g, _branch(out), "docs/D.md") is not None


def test_the_cli_queue_path_goes_through_main(tmp_path, kit, monkeypatch, capsys):
    from foundry_coordinator import cli, prep_queue
    kd, root = kit
    g = seed(tmp_path, kd)
    kit_v11(kd, root)
    c = SimpleNamespace(store=None, projects={"crash": SimpleNamespace(
        profile=SimpleNamespace(workspace=str(g)))})
    built = []
    monkeypatch.setattr(cli, "build", lambda a, **kw: built.append(a) or c)
    monkeypatch.setattr(cli, "version_guard", lambda a: "")
    monkeypatch.setattr(prep_queue, "add", lambda c_, pid, kind, msg, **kw: {"id": "pq-9"})
    code = cli.main(["--state", str(tmp_path / "st"), "kit", "upgrade", "--repo", str(g),
                     "--kit-dir", str(kd), "--queue", "crash"])
    out = capsys.readouterr().out
    assert code == 0 and built and "KIT QUEUED as Repo change pq-9" in out


# --------------------------------------------------------------------------- the check's fixes

def test_a_branch_landed_as_a_patch_is_not_named_again(tmp_path, kit):
    kd, root = kit
    g = seed(tmp_path, kd)
    kit_v11(kd, root)
    code, out = run(args(g, kd))
    first = _branch(out)
    # the prep queue lands a branch as a patch: a new commit with the same change
    git(g, "-c", "user.name=t", "-c", "user.email=t@t", "cherry-pick", first)
    _write(g, {"src/other.lua": "return 2\n"})
    _commit_all(g)
    assert KU.unlanded(str(g), git(g, "rev-parse", "HEAD"), KU.plan(str(g), kd)) == []


def test_upgrades_must_be_a_list_and_ids_must_be_ascii_digits(tmp_path, kit):
    kd, root = kit
    g = seed(tmp_path, kd)
    _relock(g, upgrades=7)
    code, out = run(args(g, kd))
    assert code == 2 and "upgrades must be a list" in out
    _relock(g, upgrades=[], x=lambda l: l["values"].update(TEST_PLACE_ID="\u0663"))
    code, out = run(args(g, kd))
    assert code == 2 and "must be a number" in out


def test_the_seed_refuses_a_value_the_upgrade_would_refuse(tmp_path):
    from tests.coordinator.test_newgame_v305 import _args
    with pytest.raises(NG.SeedError, match="--package-name"):
        NG.seed(_args(tmp_path, tmp_path / "x", package_name='a"b'), say=lambda m: None)


def test_an_ignored_entry_leaves_pending(tmp_path, kit):
    kd, root = kit
    g = seed(tmp_path, kd)
    _write(g, {"notkit.txt": "x\n"})
    _commit_all(g)
    _relock(g, x=lambda l: (l["files"].update({"notkit.txt": "1" * 64}),
                            l.setdefault("pending", {}).update({"notkit.txt": "2" * 64})))
    kit_v11(kd, root)
    code, out = run(args(g, kd))
    lock = json.loads(show(g, _branch(out), NG.LOCK_REL))
    assert "notkit.txt" not in lock["pending"] and lock["files"]["notkit.txt"] == "1" * 64
    assert "IGNORED notkit.txt" in out
